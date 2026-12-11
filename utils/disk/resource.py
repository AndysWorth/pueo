"""Disk and memory sensing for the HA host via 'ha host info' and /proc/meminfo."""

import asyncio
import os
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Optional

if TYPE_CHECKING:
    from utils.disk.host_health import HostHealthFinding

import yaml as _yaml

from interfaces import SSHClientProtocol
from utils.core.logging import get_logger

log = get_logger("resource")

# Host-health kinds that can recur without being a fresh incident; card stays
# open until the finding has been absent for the full reinvestigate window.
_RECURRING_HOST_KINDS = frozenset({"memory_pressure", "memory_low"})
# supervisor_* kinds are also recurring (prefix-matched in _is_recurring_host_kind).
_SEVERITY_ORDER: dict[str, int] = {"INFO": 0, "WARN": 1, "HIGH": 2, "CRITICAL": 3}


def _is_recurring_host_kind(kind: str) -> bool:
    return kind in _RECURRING_HOST_KINDS or kind.startswith("supervisor_")


def _update_card_recurrence(
    watch_dir: str, nid: str, count: int, last_at: float
) -> None:
    """Update recurrence_count and last_suppressed_at in an existing card JSON file."""
    import json
    from pathlib import Path as _Path

    card_path = _Path(watch_dir) / f"{nid}.json"
    try:
        data = json.loads(card_path.read_text())
        data["payload"]["recurrence_count"] = count
        data["payload"]["last_suppressed_at"] = last_at
        card_path.write_text(json.dumps(data, indent=2))
    except Exception:  # nosec B110
        pass


def load_resource_samples(db_path: str, days: float = 30.0) -> "list[dict]":
    """Return resource_samples rows newer than ``days`` days, ordered by ts ascending."""
    import sqlite3

    cutoff = time.time() - days * 86400
    rows: list[dict] = []
    try:
        with sqlite3.connect(db_path) as conn:
            for row in conn.execute(
                "SELECT ts, mem_available_mb, mem_total_mb, swap_used_mb, swap_total_mb,"
                "       psi_some_avg300, oom_kill_total, disk_free_gb"
                " FROM resource_samples WHERE ts >= ? ORDER BY ts",
                (cutoff,),
            ):
                rows.append(
                    {
                        "ts": row[0],
                        "mem_available_mb": row[1],
                        "mem_total_mb": row[2],
                        "swap_used_mb": row[3],
                        "swap_total_mb": row[4],
                        "psi_some_avg300": row[5],
                        "oom_kill_total": row[6],
                        "disk_free_gb": row[7],
                    }
                )
    except Exception:  # nosec B110 — table may not exist yet
        pass
    return rows


class DiskCriticalError(Exception):
    """Raised when HA disk free space is below the critical threshold, blocking backup creation."""


@dataclass
class ResourceStatus:
    disk_free_gb: float
    disk_total_gb: float
    disk_used_gb: float
    mem_available_mb: float
    mem_total_mb: float
    disk_warn: bool
    disk_critical: bool
    mem_warn: bool


def _parse_host_info(output: str) -> tuple[float, float, float]:
    """Extract disk_free, disk_total, disk_used from 'ha host info' YAML output."""
    data = _yaml.safe_load(output)
    return float(data["disk_free"]), float(data["disk_total"]), float(data["disk_used"])


def _parse_meminfo(output: str) -> tuple[float, float]:
    """Parse MemAvailable and MemTotal from /proc/meminfo, returning values in MB."""
    mem_available_kb = 0
    mem_total_kb = 0
    for line in output.splitlines():
        if line.startswith("MemAvailable:"):
            mem_available_kb = int(line.split()[1])
        elif line.startswith("MemTotal:"):
            mem_total_kb = int(line.split()[1])
    return mem_available_kb / 1024.0, mem_total_kb / 1024.0


async def poll_host_resources(
    ssh_client: SSHClientProtocol,
    disk_warn_gb: float,
    disk_critical_gb: float,
    mem_warn_mb: float,
) -> ResourceStatus:
    """Fetch disk and memory state from the HA host via SSH."""
    _, host_info_out, _ = await ssh_client.run("ha host info", check=False)
    disk_free, disk_total, disk_used = _parse_host_info(host_info_out)

    _, meminfo_out, _ = await ssh_client.run("cat /proc/meminfo", check=False)
    mem_available_mb, mem_total_mb = _parse_meminfo(meminfo_out)

    return ResourceStatus(
        disk_free_gb=disk_free,
        disk_total_gb=disk_total,
        disk_used_gb=disk_used,
        mem_available_mb=mem_available_mb,
        mem_total_mb=mem_total_mb,
        disk_warn=disk_free < disk_warn_gb,
        disk_critical=disk_free < disk_critical_gb,
        mem_warn=mem_available_mb < mem_warn_mb,
    )


# Fraction of the soft FD limit at which Pueo warns about its own FD usage (#769).
FD_WARN_FRACTION = 0.8


def count_open_fds() -> int:
    """Return the number of file descriptors open in this process, or -1 if unknown."""
    try:
        return len(os.listdir("/dev/fd"))
    except OSError:
        return -1


def fd_soft_limit() -> int:
    """Return this process's soft RLIMIT_NOFILE, or -1 if unknown/unlimited."""
    try:
        import resource

        soft, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
        return -1 if soft == resource.RLIM_INFINITY else int(soft)
    except (ImportError, ValueError, OSError):
        return -1


def fd_usage_high(open_fds: int, limit: int) -> bool:
    """True when open_fds exceeds FD_WARN_FRACTION of a known limit."""
    if open_fds < 0 or limit <= 0:
        return False
    return open_fds > limit * FD_WARN_FRACTION


# Cached last-known resource state — updated by ResourcePoller after each successful poll.
# execute_remote_backup() reads this to block when disk is critically low.
_last_resource_status: Optional[ResourceStatus] = None


def update_resource_status(status: ResourceStatus) -> None:
    """Store the latest poll result so execute_remote_backup() can check it without an extra SSH call."""
    global _last_resource_status
    _last_resource_status = status


def get_resource_status() -> Optional[ResourceStatus]:
    """Return the last cached resource poll result, or None if not yet polled."""
    return _last_resource_status


def check_disk_not_critical(disk_critical_gb: float) -> None:
    """Raise DiskCriticalError if the cached resource status shows disk below the critical threshold."""
    if _last_resource_status is not None and _last_resource_status.disk_critical:
        raise DiskCriticalError(
            f"HA disk free ({_last_resource_status.disk_free_gb:.1f} GB) is below critical "
            f"threshold ({disk_critical_gb} GB) — backup creation blocked."
        )


# Minimum time between automated recovery attempts when disk stays CRITICAL.
_RECOVERY_COOLDOWN_SECONDS = 1800


class ResourcePoller:
    """Polls HA disk/memory on a fixed interval; sends approval alerts on first threshold breach."""

    def __init__(
        self,
        ssh_client: SSHClientProtocol,
        notifier,  # NotifierProtocol — not typed to avoid circular import
        interval_seconds: float,
        disk_warn_gb: float,
        disk_critical_gb: float,
        mem_warn_mb: float,
        rest_client=None,  # Optional[HARestClientProtocol] — not typed to avoid circular import
        llm_client=None,  # Optional[LLMClientProtocol] — not typed to avoid circular import
        knowledge_store=None,  # Optional[KnowledgeStoreClientProtocol]
        db_path: str = "",
    ) -> None:
        self._ssh = ssh_client
        self._notifier = notifier
        self._interval = interval_seconds
        self._disk_warn_gb = disk_warn_gb
        self._disk_critical_gb = disk_critical_gb
        self._mem_warn_mb = mem_warn_mb
        self._rest_client = rest_client
        self._llm_client = llm_client
        self._knowledge_store = knowledge_store
        self._db_path = db_path
        self._alerted: set[str] = set()
        self._alerted_host: set[str] = (
            set()
        )  # bare finding keys from _check_host_health
        # Confirm/clear hysteresis counters for host-health findings (in memory; restart re-confirms)
        self._host_confirm_counts: dict[str, int] = {}
        self._host_absent_counts: dict[str, int] = {}
        self._host_key_kinds: dict[str, str] = {}  # key → kind (tracked while present)
        self._host_key_severity: dict[str, str] = {}  # key → severity at alert time
        self._host_clear_since: dict[str, float] = (
            {}
        )  # key → time first seen clear (recurring kinds; delays resolution until full window)
        self._last_recovery_at: float = 0.0
        self._last_prune_day: int = 0

    async def run(self) -> None:
        """Poll indefinitely — start via asyncio.create_task()."""
        while True:
            _outcome = ""
            # Local FD check runs before SSH so it still reports when FD
            # exhaustion is the reason SSH is failing (#769).
            _open_fds = count_open_fds()
            _fd_limit = fd_soft_limit()
            if fd_usage_high(_open_fds, _fd_limit):
                log.warning("fd_warn", open_fds=_open_fds, fd_limit=_fd_limit)
            try:
                status = await poll_host_resources(
                    self._ssh,
                    self._disk_warn_gb,
                    self._disk_critical_gb,
                    self._mem_warn_mb,
                )
                update_resource_status(status)
                _pct = (
                    round(100 * status.disk_used_gb / status.disk_total_gb, 1)
                    if status.disk_total_gb
                    else 0
                )
                _outcome = f"Disk {_pct}% ({status.disk_free_gb:.1f} GB free)"
                try:
                    from utils.agent.supervisor import publish_event

                    _mem_used_pct = (
                        round(
                            100
                            * (status.mem_total_mb - status.mem_available_mb)
                            / status.mem_total_mb,
                            1,
                        )
                        if status.mem_total_mb
                        else 0
                    )
                    publish_event(
                        {
                            "event_type": "resource",
                            "disk_free_gb": status.disk_free_gb,
                            "disk_used_pct": (
                                round(
                                    100 * status.disk_used_gb / status.disk_total_gb, 1
                                )
                                if status.disk_total_gb
                                else 0
                            ),
                            "mem_free_gb": round(status.mem_available_mb / 1024, 2),
                            "mem_used_pct": _mem_used_pct,
                            "disk_critical": status.disk_critical,
                            "disk_warn": status.disk_warn,
                        }
                    )
                except Exception:  # nosec B110 — SSE publish is best-effort
                    pass
                try:
                    from utils.disk.memory_usage import (
                        fetch_memory_breakdown,
                        update_memory_breakdown,
                    )

                    _mem_breakdown = await fetch_memory_breakdown(self._ssh)
                    update_memory_breakdown(_mem_breakdown)
                except Exception as _me:  # nosec B110 — never block disk alerts
                    log.warning("memory_breakdown_poll_failed", error=str(_me))
                try:
                    from utils.disk.host_health import (
                        fetch_host_health,
                        update_host_health,
                    )

                    _host_health = await fetch_host_health(self._ssh)
                    update_host_health(_host_health)
                except Exception as _he:  # nosec B110 — never block disk alerts
                    log.warning("host_health_poll_failed", error=str(_he))
                try:
                    import config as _cfg_rs
                    from utils.disk.host_health import get_host_health as _ghh_rs

                    _hh_rs = _ghh_rs()
                    _db_rs = self._db_path or _cfg_rs.DB_PATH
                    _now_rs = time.time()
                    await asyncio.to_thread(
                        self._insert_resource_sample,
                        _db_rs,
                        _now_rs,
                        status.mem_available_mb,
                        status.mem_total_mb,
                        _hh_rs.swap_used_mb if _hh_rs else None,
                        _hh_rs.swap_total_mb if _hh_rs else None,
                        _hh_rs.psi_some_avg300 if _hh_rs else None,
                        _hh_rs.oom_kill_total if _hh_rs else None,
                        status.disk_free_gb,
                    )
                    _today_rs = int(_now_rs) // 86400
                    if _today_rs > self._last_prune_day:
                        await asyncio.to_thread(
                            self._prune_resource_samples, _db_rs, _now_rs
                        )
                        self._last_prune_day = _today_rs
                except Exception:  # nosec B110 — never block disk alerts
                    pass
                log.info(
                    "resource_poll",
                    disk_free_gb=status.disk_free_gb,
                    mem_available_mb=round(status.mem_available_mb),
                    disk_warn=status.disk_warn,
                    disk_critical=status.disk_critical,
                    mem_warn=status.mem_warn,
                    open_fds=_open_fds,
                    fd_limit=_fd_limit,
                )
                await self._check_and_alert(status)
                await self._check_host_health(status)
                await self._wake_netalertx_on_disk_recovery(status.disk_free_gb)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                log.error(
                    "resource_poll_failed",
                    error=str(e),
                    open_fds=_open_fds,
                    fd_limit=_fd_limit,
                )
            try:
                from utils.agent.supervisor import get_supervisor_instance

                _sv = get_supervisor_instance()
                if _sv is not None:
                    _sv.touch("resource_poll", outcome=_outcome)
            except Exception:  # nosec B110
                pass
            from utils.agent.supervisor import supervised_sleep as _sup_sleep_rp

            await _sup_sleep_rp("resource_poll", self._interval)

    async def _check_and_alert(self, status: ResourceStatus) -> None:
        """Send alerts for new threshold breaches; suppress duplicates until the condition clears."""
        if status.disk_critical:
            log.critical(
                "disk_critical",
                disk_free_gb=status.disk_free_gb,
                threshold_gb=self._disk_critical_gb,
            )

            # Suppress disk alerts during a known update window (image pull temporarily
            # consumes several GB). Still alert if below the Supervisor's hard floor
            # (1.0 GB) + 0.3 GB safety margin — the Supervisor will block ALL operations
            # at that point regardless.
            _supervisor_alert_floor = 1.3  # floor + margin
            try:
                from agents.ha_update_manager import (
                    is_update_in_flight as _is_uif,
                    update_min_disk_in_flight as _upd_min,
                )

                if (
                    _is_uif(db_path=self._db_path)
                    and status.disk_free_gb >= _supervisor_alert_floor
                ):
                    _upd_min(status.disk_free_gb, db_path=self._db_path)
                    try:
                        from utils.core.timeline import write_timeline_event

                        write_timeline_event(
                            "WARN",
                            "resource",
                            f"Disk dip during update: {status.disk_free_gb:.1f} GB free"
                            f" (expected during image pull — monitoring suppressed)",
                            {"disk_free_gb": status.disk_free_gb},
                        )
                    except Exception:  # nosec B110
                        pass
                    self._alerted.add("disk_critical")
                    return
                # Even during an update, track the minimum disk reached.
                if _is_uif(db_path=self._db_path):
                    _upd_min(status.disk_free_gb, db_path=self._db_path)
            except Exception:  # nosec B110
                pass

            # Run auto-safe recovery when first breaching CRITICAL, then retry if
            # disk stays critical beyond the cooldown window.
            cooldown_elapsed = (
                time.monotonic() - self._last_recovery_at
            ) > _RECOVERY_COOLDOWN_SECONDS
            is_first_breach = "disk_critical" not in self._alerted

            auto_summary = None
            disk_free_after_gb: Optional[float] = None
            if is_first_breach or cooldown_elapsed:
                try:
                    import config as _cfg
                    from utils.disk.disk_recovery import run_safe_disk_recovery

                    if _cfg.DISK_RECOVERY_AUTO_ENABLED:
                        _inv_ctx = (
                            f"Disk free: {status.disk_free_gb:.2f} GB"
                            f" (total: {status.disk_total_gb:.2f} GB)."
                            f" Critical threshold: {self._disk_critical_gb} GB."
                        )
                        _rdr_days = _cfg.DISK_RECOVERY_RECORDER_KEEP_DAYS
                        _jnl_mb = _cfg.DISK_RECOVERY_JOURNAL_MAX_MB
                        _self = self

                        # Recovery runs inside the work item so the poll loop is
                        # never blocked waiting on a busy queue.  The fallback direct-
                        # await path captures auto_summary so the HITL card can include
                        # post-recovery disk state; the work-queue path skips that
                        # (recovery hasn't run yet when the card is built).
                        _recovery_out: list = []

                        async def _disk_recovery_coro(
                            inv_ctx: str = _inv_ctx,
                            rdr_days: int = _rdr_days,
                            jnl_mb: int = _jnl_mb,
                        ) -> None:
                            try:
                                _s = await run_safe_disk_recovery(
                                    ssh_client=_self._ssh,
                                    rest_client=_self._rest_client,
                                    recorder_keep_days=rdr_days,
                                    journal_max_mb=jnl_mb,
                                    llm_client=_self._llm_client,
                                    knowledge_store=_self._knowledge_store,
                                    initial_context=inv_ctx,
                                    notifier=_self._notifier,
                                    db_path=_self._db_path or _cfg.DB_PATH,
                                )
                                _recovery_out.append(_s)
                            except Exception:  # nosec B110
                                pass
                            try:
                                from agents import ha_agent_advanced as _adv

                                await _adv.offload_pending_backups(
                                    ssh_client=_self._ssh
                                )
                                await _adv.enforce_ha_retention(
                                    ssh_client=_self._ssh,
                                    force_critical=True,
                                )
                            except Exception:  # nosec B110
                                pass

                        from utils.agent.work_queue import (
                            PRIORITY_HIGH,
                            WorkItem,
                            get_work_queue_or_none,
                        )

                        _wq = get_work_queue_or_none()
                        if _wq is not None:
                            await _wq.submit(
                                WorkItem(
                                    priority=PRIORITY_HIGH,
                                    activity_type="disk_recovery",
                                    description="Disk space critical — recovery",
                                    dedup_key="disk_recovery",
                                    suppress_while_running=frozenset(),
                                    coro_factory=_disk_recovery_coro,
                                )
                            )
                        else:
                            await _disk_recovery_coro()
                            # Capture result for card building (work-queue path
                            # will have auto_summary=None; card omits those fields).
                            if _recovery_out:
                                auto_summary = _recovery_out[0]
                            # Re-poll to get post-recovery free space.
                            try:
                                _post = await poll_host_resources(
                                    self._ssh,
                                    self._disk_warn_gb,
                                    self._disk_critical_gb,
                                    self._mem_warn_mb,
                                )
                                disk_free_after_gb = _post.disk_free_gb
                                update_resource_status(_post)
                            except Exception:  # nosec B110
                                pass

                    self._last_recovery_at = time.monotonic()
                except Exception as _e:  # nosec B110
                    log.warning("disk_recovery_auto_failed", error=str(_e))

            # Only send an approval card on the first breach or after a successful recovery
            # retry (cooldown elapsed). Subsequent polls within the cooldown are silent.
            if is_first_breach or cooldown_elapsed:
                import sqlite3 as _sqlite3

                import config as _cfg  # type: ignore[assignment]
                from utils.hitl.card_types import CARD_TYPE_DISK_RECOVERY
                from utils.hitl.hitl_tracker import (
                    mark_card_sent,
                    should_send_card,
                )

                _db = self._db_path or _cfg.DB_PATH
                with _sqlite3.connect(_db) as _sup_conn:
                    # Cooldown-elapsed retries bypass the pending-state guard so the
                    # poller can re-send while disk stays critical; explicit user
                    # suppression (rejection cooldown, known issues) still blocks.
                    if not should_send_card(
                        _sup_conn,
                        "resource:disk_critical",
                        skip_pending_check=cooldown_elapsed and not is_first_breach,
                    ):
                        self._alerted.add("disk_critical")
                        if is_first_breach or cooldown_elapsed:
                            await self._maybe_send_migrate_card()
                        return

                auto_actions: list[dict] = []
                if auto_summary:
                    for act in auto_summary.actions:
                        auto_actions.append(
                            {
                                "name": act.name,
                                "success": act.success,
                                "message": act.message,
                                "bytes_freed": act.bytes_freed,
                            }
                        )

                ranked_hitl_options = [
                    {
                        "name": "Repack recorder database",
                        "description": (
                            "Compact the HA recorder SQLite file (home-assistant_v2.db). "
                            "Frees physical space previously occupied by deleted history rows. "
                            "Requires extra free space (~2.5× DB size) and takes several minutes."
                        ),
                        "estimated_savings": "up to several GB",
                        "risk": "LOW",
                        "action_key": "repack_recorder",
                    },
                    {
                        "name": "Aggressive recorder purge (7 days)",
                        "description": (
                            "Reduce history retention to 7 days instead of "
                            f"{_cfg.DISK_RECOVERY_RECORDER_KEEP_DAYS} days."
                        ),
                        "estimated_savings": "hundreds of MB to several GB",
                        "risk": "LOW",
                        "action_key": "aggressive_purge_7d",
                    },
                    {
                        "name": "Clear supervisor temp files",
                        "description": (
                            "Remove leftover temp files from failed HA backup attempts "
                            "in /mnt/data/supervisor/tmp/. Can be very large (up to 60 GB) "
                            "if backups repeatedly failed mid-write."
                        ),
                        "estimated_savings": "0 to 60 GB",
                        "risk": "LOW",
                        "action_key": "clean_tmp",
                    },
                    {
                        "name": "Offload and delete old backups from HA",
                        "description": (
                            "Offload any remaining HA-only backups to Pueo, then delete "
                            "confirmed-local backups from HA (keeping the newest one)."
                        ),
                        "estimated_savings": "backup size × count",
                        "risk": "MEDIUM",
                        "action_key": "offload_backups",
                    },
                ]

                # Scan for orphaned add-on data directories and add as approval option.
                orphaned_addons: list = []
                try:
                    from utils.disk.disk_recovery import scan_orphaned_addon_dirs

                    orphaned_addons = await scan_orphaned_addon_dirs(self._ssh)
                    if orphaned_addons:
                        total_bytes = sum(o.size_bytes for o in orphaned_addons)
                        slugs = ", ".join(o.slug for o in orphaned_addons)
                        ranked_hitl_options.append(
                            {
                                "name": "Remove orphaned app data directories",
                                "description": (
                                    f"Delete leftover data directories for uninstalled apps: "
                                    f"{slugs}. These exist in /mnt/data/supervisor/addons/ "
                                    f"and/or /app_configs/ but are no longer installed."
                                ),
                                "estimated_savings": f"~{total_bytes // (1024 * 1024)} MB",
                                "risk": "LOW",
                                "action_key": "cleanup_orphaned_addon_dirs",
                                "orphaned_slugs": [  # type: ignore[dict-item]
                                    {
                                        "slug": o.slug,
                                        "paths": o.paths,
                                        "size_display": o.size_display,
                                    }
                                    for o in orphaned_addons
                                ],
                            }
                        )
                except Exception as _oe:  # nosec B110 — best-effort
                    log.warning("orphaned_addon_scan_failed", error=str(_oe))

                # Best-effort deep disk analysis — determines whether the approval options
                # are likely to resolve the issue and names the primary culprit if not.
                disk_analysis: dict = {}
                try:
                    from utils.disk.disk_recovery import build_disk_conclusion
                    from utils.disk.disk_usage import (
                        fetch_addon_persistent_sizes,
                        fetch_top_consumers_flat,
                        get_disk_breakdown,
                    )

                    breakdown = get_disk_breakdown()
                    if breakdown:
                        addon_name_map: dict = {}
                        if len(breakdown.sections) > 2:
                            for _item in breakdown.sections[2].items:
                                _slug = _item.path.rstrip("/").rsplit("/", 1)[-1]
                                addon_name_map[_slug] = _item.name

                        top_consumers = fetch_top_consumers_flat(breakdown)
                        addon_persistent: list = []
                        try:
                            addon_persistent = await fetch_addon_persistent_sizes(
                                self._ssh, addon_name_map
                            )
                        except Exception:  # nosec B110 — best-effort
                            pass

                        _dfa = (
                            disk_free_after_gb
                            if disk_free_after_gb is not None
                            else status.disk_free_gb
                        )
                        ha_config_bytes = (
                            breakdown.sections[0].total_bytes
                            if breakdown.sections
                            else 0
                        )
                        backup_bytes = (
                            breakdown.sections[1].total_bytes
                            if len(breakdown.sections) > 1
                            else 0
                        )
                        disk_analysis = build_disk_conclusion(
                            top_consumers=top_consumers,
                            addon_persistent=addon_persistent,
                            auto_savings_mb=(
                                auto_summary.total_freed_mb if auto_summary else 0.0
                            ),
                            disk_free_after_gb=_dfa,
                            disk_critical_gb=self._disk_critical_gb,
                            hitl_options=ranked_hitl_options,
                            backup_section_bytes=backup_bytes,
                            ha_config_section_bytes=ha_config_bytes,
                        )
                except Exception as _e:  # nosec B110 — analysis is best-effort
                    log.warning("disk_analysis_failed", error=str(_e))

                # Use the investigation report embedded in auto_summary (if the LLM-guided
                # path ran inside run_safe_disk_recovery). Falls back to heuristic text.
                if (
                    auto_summary is not None
                    and auto_summary.investigation_report is not None
                ):
                    disk_analysis = _serialize_analysis(
                        auto_summary.investigation_report, disk_analysis, False
                    )
                else:
                    disk_analysis = {**disk_analysis, "source": "heuristic"}

                body_lines = [
                    f"Disk free: {status.disk_free_gb:.1f} GB — below critical threshold "
                    f"{self._disk_critical_gb} GB. Backup creation is blocked.",
                ]
                if auto_summary and auto_summary.succeeded:
                    freed_mb = auto_summary.total_freed_mb
                    body_lines.append(
                        f"\nAuto-recovery ran {len(auto_summary.succeeded)} safe step(s)"
                        + (f", freeing ~{freed_mb:.0f} MB." if freed_mb > 0 else ".")
                    )
                    for act in auto_summary.succeeded:
                        body_lines.append(f"  ✓ {act.message}")
                if auto_summary and auto_summary.failed:
                    for act in auto_summary.failed:
                        body_lines.append(f"  ✗ {act.name}: {act.message}")
                if disk_free_after_gb is not None:
                    still_critical = disk_free_after_gb < self._disk_critical_gb
                    body_lines.append(
                        f"\nDisk after auto-recovery: {disk_free_after_gb:.1f} GB"
                        + (
                            " — still CRITICAL, manual action required."
                            if still_critical
                            else " — recovered."
                        )
                    )

                from utils.hitl.hitl_tracker import stable_nid as _stable_nid

                _disk_crit_key = "resource:disk_critical"
                # Mark sent before writing file — avoids the "not sent" DB state if
                # Pueo restarts between the file write and the mark_card_sent call.
                with _sqlite3.connect(_db) as _sup_conn2:
                    mark_card_sent(
                        _sup_conn2,
                        _disk_crit_key,
                        CARD_TYPE_DISK_RECOVERY,
                        f"Disk CRITICAL: {status.disk_free_gb:.1f} GB free",
                    )
                await self._notifier.send(
                    subject="Pueo CRITICAL: HA disk almost full",
                    body="\n".join(body_lines),
                    payload={
                        "notification_id": _stable_nid(_disk_crit_key),
                        "card_type": CARD_TYPE_DISK_RECOVERY,
                        "suppression_key": _disk_crit_key,
                        "type": "resource_alert",
                        "severity": "CRITICAL",
                        "disk_free_gb": status.disk_free_gb,
                        "disk_free_after_gb": disk_free_after_gb,
                        "disk_total_gb": status.disk_total_gb,
                        "mem_available_mb": round(status.mem_available_mb),
                        "auto_actions_taken": auto_actions,
                        "ranked_hitl_options": ranked_hitl_options,
                        "disk_analysis": disk_analysis,
                    },
                )
                try:
                    from utils.core.timeline import write_timeline_event

                    write_timeline_event(
                        "CRITICAL",
                        "resource",
                        f"Disk CRITICAL: {status.disk_free_gb:.1f} GB free"
                        f" — below {self._disk_critical_gb} GB threshold",
                        {
                            "disk_free_gb": status.disk_free_gb,
                            "disk_free_after_gb": disk_free_after_gb,
                            "disk_total_gb": status.disk_total_gb,
                        },
                    )
                except Exception:  # nosec B110
                    pass
                self._alerted.add("disk_critical")

                # If NetAlertX is running as an HA add-on and the user has a
                # Docker host configured, suggest migrating it off HA.
                if is_first_breach or cooldown_elapsed:
                    await self._maybe_send_migrate_card()
        else:
            if "disk_critical" in self._alerted:
                import config as _cfg  # type: ignore[assignment]
                from utils.hitl.hitl_tracker import resolve_card, stable_nid

                _nid = stable_nid("resource:disk_critical")
                resolve_card(
                    _cfg.NOTIFY_WATCH_DIR,
                    _nid,
                    db_path=self._db_path or _cfg.DB_PATH,
                    card_key="resource:disk_critical",
                )
                try:
                    from utils.core.timeline import write_timeline_event

                    write_timeline_event(
                        "INFO",
                        "resource",
                        f"Disk critical alert cleared — free space now above threshold"
                        f" ({status.disk_free_gb:.1f} GB free)",
                        {
                            "disk_free_gb": status.disk_free_gb,
                            "threshold_gb": self._disk_critical_gb,
                            "resolution": "cleared",
                        },
                    )
                except Exception:  # nosec B110
                    pass
            self._alerted.discard("disk_critical")
            if status.disk_warn:
                if "disk_warn" not in self._alerted:
                    # Suppress WARN during update window — same floor check as CRITICAL.
                    try:
                        from agents.ha_update_manager import (
                            is_update_in_flight as _is_uif_w,
                            update_min_disk_in_flight as _upd_min_w,
                        )

                        if (
                            _is_uif_w(db_path=self._db_path)
                            and status.disk_free_gb >= 1.3
                        ):
                            _upd_min_w(status.disk_free_gb, db_path=self._db_path)
                            try:
                                from utils.core.timeline import write_timeline_event

                                write_timeline_event(
                                    "INFO",
                                    "resource",
                                    f"Disk warn during update: {status.disk_free_gb:.1f} GB free"
                                    f" (expected during image pull — monitoring suppressed)",
                                    {"disk_free_gb": status.disk_free_gb},
                                )
                            except Exception:  # nosec B110
                                pass
                            self._alerted.add("disk_warn")
                    except Exception:  # nosec B110
                        pass
                if "disk_warn" not in self._alerted:
                    import sqlite3 as _sqlite3

                    import config as _cfg  # type: ignore[assignment]
                    from utils.hitl.hitl_tracker import (
                        mark_card_sent,
                        should_send_card,
                    )

                    _db_w = self._db_path or _cfg.DB_PATH
                    with _sqlite3.connect(_db_w) as _sup_w:
                        _send_warn = should_send_card(_sup_w, "resource:disk_warn")
                    if not _send_warn:
                        self._alerted.add("disk_warn")
                    else:
                        log.warning(
                            "disk_warn",
                            disk_free_gb=status.disk_free_gb,
                            threshold_gb=self._disk_warn_gb,
                        )

                        # Proactive cleanup at WARN level — route through work queue so
                        # SSH/REST writes don't overlap with active repair sessions (ADR 026).
                        warn_summary = None
                        if _cfg.DISK_RECOVERY_AUTO_ENABLED:
                            _self = self
                            _rdr_days_w = _cfg.DISK_RECOVERY_RECORDER_KEEP_DAYS
                            _jnl_mb_w = _cfg.DISK_RECOVERY_JOURNAL_MAX_MB

                            async def _warn_recovery_coro() -> None:
                                nonlocal warn_summary
                                from utils.disk.disk_recovery import (
                                    run_safe_disk_recovery as _rsd,
                                )

                                try:
                                    _result = await _rsd(
                                        ssh_client=_self._ssh,
                                        rest_client=_self._rest_client,
                                        recorder_keep_days=_rdr_days_w,
                                        journal_max_mb=_jnl_mb_w,
                                    )
                                    warn_summary = _result
                                except Exception as _we:  # nosec B110
                                    log.warning(
                                        "disk_recovery_warn_failed", error=str(_we)
                                    )
                                try:
                                    from agents import ha_agent_advanced as _adv

                                    await _adv.offload_pending_backups(
                                        ssh_client=_self._ssh
                                    )
                                    await _adv.enforce_ha_retention(
                                        ssh_client=_self._ssh,
                                        force_critical=False,
                                    )
                                except Exception:  # nosec B110
                                    pass
                                _self._last_recovery_at = time.monotonic()

                            from utils.agent.work_queue import (
                                PRIORITY_LOW,
                                WorkItem,
                                get_work_queue_or_none,
                            )

                            _wq_warn = get_work_queue_or_none()
                            if _wq_warn is not None:
                                await _wq_warn.submit(
                                    WorkItem(
                                        priority=PRIORITY_LOW,
                                        activity_type="disk_recovery",
                                        description="Disk space warn — proactive recovery",
                                        dedup_key="disk_recovery_warn",
                                        suppress_while_running=frozenset(),
                                        coro_factory=_warn_recovery_coro,
                                    )
                                )
                            else:
                                await _warn_recovery_coro()
                                self._last_recovery_at = time.monotonic()

                        warn_body = (
                            f"Disk free: {status.disk_free_gb:.1f} GB — below warning threshold "
                            f"{self._disk_warn_gb} GB."
                        )
                        if warn_summary and warn_summary.succeeded:
                            freed_mb = warn_summary.total_freed_mb
                            warn_body += (
                                f"\nProactive recovery freed ~{freed_mb:.0f} MB."
                                if freed_mb > 0
                                else "\nProactive recovery ran; space freed will reflect in the next poll."
                            )

                        from utils.hitl.hitl_tracker import stable_nid as _stable_nid_w

                        _disk_warn_key = "resource:disk_warn"
                        with _sqlite3.connect(_db_w) as _sup_w2:
                            mark_card_sent(
                                _sup_w2,
                                _disk_warn_key,
                                "resource_alert",
                                f"Disk WARN: {status.disk_free_gb:.1f} GB free",
                            )
                        await self._notifier.send(
                            subject="Pueo WARNING: HA disk space low",
                            body=warn_body,
                            payload={
                                "notification_id": _stable_nid_w(_disk_warn_key),
                                "suppression_key": _disk_warn_key,
                                "type": "resource_alert",
                                "severity": "WARN",
                                "disk_free_gb": status.disk_free_gb,
                                "disk_total_gb": status.disk_total_gb,
                                "mem_available_mb": round(status.mem_available_mb),
                            },
                        )
                        try:
                            from utils.core.timeline import write_timeline_event

                            write_timeline_event(
                                "WARN",
                                "resource",
                                f"Disk WARN: {status.disk_free_gb:.1f} GB free"
                                f" — below {self._disk_warn_gb} GB threshold",
                                {"disk_free_gb": status.disk_free_gb},
                            )
                        except Exception:  # nosec B110
                            pass
                        self._alerted.add("disk_warn")
            else:
                if "disk_warn" in self._alerted:
                    import sqlite3 as _sqlite3

                    import config as _cfg  # type: ignore[assignment]
                    from utils.hitl.hitl_tracker import mark_card_resolved

                    with _sqlite3.connect(self._db_path or _cfg.DB_PATH) as _rw:
                        mark_card_resolved(_rw, "resource:disk_warn")
                    try:
                        from utils.core.timeline import write_timeline_event

                        write_timeline_event(
                            "INFO",
                            "resource",
                            f"Disk warning cleared — free space now above threshold"
                            f" ({status.disk_free_gb:.1f} GB free)",
                            {
                                "disk_free_gb": status.disk_free_gb,
                                "threshold_gb": self._disk_warn_gb,
                                "resolution": "cleared",
                            },
                        )
                    except Exception:  # nosec B110
                        pass
                self._alerted.discard("disk_warn")

    # ------------------------------------------------------------------
    # Host-health detection and investigation dispatch
    # ------------------------------------------------------------------

    def _read_last_boot_ts(self, db_path: str) -> Optional[float]:
        """Read the stored boot timestamp from user_prefs, or None if absent."""
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                row = _conn.execute(
                    "SELECT value FROM user_prefs WHERE key = 'host_health:last_boot_ts'"
                ).fetchone()
                return float(row[0]) if row else None
        except Exception:  # nosec B110 — table may not exist yet
            return None

    def _write_last_boot_ts(self, db_path: str, boot_ts: float) -> None:
        """Persist the current boot timestamp into user_prefs."""
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                _conn.execute(
                    "INSERT INTO user_prefs (key, value) VALUES ('host_health:last_boot_ts', ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (str(boot_ts),),
                )
                _conn.commit()
        except Exception as _e:  # nosec B110
            log.warning("host_health_boot_ts_write_failed", error=str(_e))

    def _read_oom_kill_total(self, db_path: str) -> Optional[int]:
        """Read the last stored OOM kill total from user_prefs, or None if absent."""
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                row = _conn.execute(
                    "SELECT value FROM user_prefs WHERE key = 'host_health:oom_kill_total'"
                ).fetchone()
                return int(row[0]) if row else None
        except Exception:  # nosec B110
            return None

    def _write_oom_kill_total(self, db_path: str, total: Optional[int]) -> None:
        """Persist (or delete) the OOM kill total in user_prefs."""
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                if total is None:
                    _conn.execute(
                        "DELETE FROM user_prefs WHERE key = 'host_health:oom_kill_total'"
                    )
                else:
                    _conn.execute(
                        "INSERT INTO user_prefs (key, value) VALUES ('host_health:oom_kill_total', ?)"
                        " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                        (str(total),),
                    )
                _conn.commit()
        except Exception as _e:  # nosec B110
            log.warning("host_health_oom_total_write_failed", error=str(_e))

    def _read_last_investigated(self, db_path: str, key: str) -> Optional[float]:
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                row = _conn.execute(
                    "SELECT value FROM user_prefs" " WHERE key = ?",
                    (f"host_health:last_investigated:{key}",),
                ).fetchone()
                return float(row[0]) if row else None
        except Exception:  # nosec B110
            return None

    def _write_last_investigated(self, db_path: str, key: str, ts: float) -> None:
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                _conn.execute(
                    "INSERT INTO user_prefs (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"host_health:last_investigated:{key}", str(ts)),
                )
                _conn.commit()
        except Exception as _e:  # nosec B110
            log.warning("host_health_last_investigated_write_failed", error=str(_e))

    def _read_recurrences(self, db_path: str, key: str) -> "list[float]":
        import json
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                row = _conn.execute(
                    "SELECT value FROM user_prefs WHERE key = ?",
                    (f"host_health:recurrences:{key}",),
                ).fetchone()
                if row:
                    return [float(x) for x in json.loads(row[0])]
        except Exception:  # nosec B110
            pass
        return []

    def _write_recurrences(
        self, db_path: str, key: str, timestamps: "list[float]"
    ) -> None:
        import json
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                _conn.execute(
                    "INSERT INTO user_prefs (key, value) VALUES (?, ?)"
                    " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (f"host_health:recurrences:{key}", json.dumps(timestamps)),
                )
                _conn.commit()
        except Exception as _e:  # nosec B110
            log.warning("host_health_recurrences_write_failed", error=str(_e))

    def _check_pueo_reboot_recent(
        self, db_path: str, window_seconds: float = 1200.0
    ) -> "tuple[bool, str]":
        """Return (is_recent, action_detail) for the last Pueo-initiated restart/reboot.

        Reads the ``pueo_action:last_restart`` user_prefs row written by
        ``record_pueo_action``.  Returns (True, detail) when the action's timestamp
        is within *window_seconds* of now, (False, '') otherwise.
        """
        import sqlite3 as _sqlite3
        import time as _time

        try:
            from utils.ha.device_availability import load_pueo_action

            with _sqlite3.connect(db_path) as _conn:
                action = load_pueo_action(_conn)
                if action is None:
                    return False, ""
                age = _time.time() - float(action.get("ts", 0))
                if age <= window_seconds:
                    detail = (
                        f"{action.get('kind', 'restart')} ({action.get('detail', '')})"
                    )
                    return True, detail
        except Exception:  # nosec B110 — table may not exist yet
            pass
        return False, ""

    def _load_known_repair_uuids(self, db_path: str) -> "set[str]":
        """Return the set of issue_ids stored for hassio domain in ha_repair_history."""
        import sqlite3 as _sqlite3

        uuids: set = set()
        try:
            with _sqlite3.connect(db_path) as _conn:
                rows = _conn.execute(
                    "SELECT issue_key FROM ha_repair_history"
                    " WHERE issue_key LIKE 'hassio/%' AND resolved_at IS NULL"
                ).fetchall()
                for (key,) in rows:
                    parts = key.split("/", 1)
                    if len(parts) == 2:
                        uuids.add(parts[1])
        except Exception:  # nosec B110 — table may not exist yet
            pass
        return uuids

    async def _wake_netalertx_on_disk_recovery(self, disk_free_gb: float) -> None:
        """Wake netalertx_setup when disk recovers above the install threshold."""
        try:
            import config as _cfg_nax
            from netalertx.installer import get_install_state as _gis_nax
            from utils.agent.supervisor import get_supervisor_instance as _gsi_nax

            if not getattr(_cfg_nax, "NETALERTX_SETUP_DESIRED", False):
                return
            _min_gb = getattr(_cfg_nax, "NETALERTX_DOCKER_MIN_DISK_GB", 5.0)
            if disk_free_gb < _min_gb:
                return
            _db = self._db_path or _cfg_nax.DB_PATH
            if _gis_nax(_db) != "NOT_INSTALLED":
                return
            _sv = _gsi_nax()
            if _sv is not None:
                _sv.wake("netalertx_setup")
        except Exception:  # nosec B110 — never block disk alerts
            pass

    @staticmethod
    def _insert_resource_sample(
        db_path: str,
        ts: float,
        mem_available_mb: float,
        mem_total_mb: float,
        swap_used_mb: Optional[float],
        swap_total_mb: Optional[float],
        psi_some_avg300: Optional[float],
        oom_kill_total: Optional[int],
        disk_free_gb: float,
    ) -> None:
        import sqlite3 as _sqlite3

        try:
            with _sqlite3.connect(db_path) as _conn:
                _conn.execute(
                    "INSERT OR REPLACE INTO resource_samples"
                    " (ts, mem_available_mb, mem_total_mb, swap_used_mb, swap_total_mb,"
                    "  psi_some_avg300, oom_kill_total, disk_free_gb)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        ts,
                        mem_available_mb,
                        mem_total_mb,
                        swap_used_mb,
                        swap_total_mb,
                        psi_some_avg300,
                        oom_kill_total,
                        disk_free_gb,
                    ),
                )
                _conn.commit()
        except Exception as _e:  # nosec B110
            log.warning("resource_sample_insert_failed", error=str(_e))

    @staticmethod
    def _prune_resource_samples(db_path: str, now: float) -> None:
        import sqlite3 as _sqlite3

        cutoff = now - 30 * 86400
        try:
            with _sqlite3.connect(db_path) as _conn:
                _conn.execute("DELETE FROM resource_samples WHERE ts < ?", (cutoff,))
                _conn.commit()
        except Exception as _e:  # nosec B110
            log.warning("resource_sample_prune_failed", error=str(_e))

    async def _check_host_health(self, status: ResourceStatus) -> None:
        """Evaluate host-health findings and dispatch investigations for new ones."""
        from utils.disk.host_health import (
            HostHealthFinding,
            evaluate_host_health,
            get_host_health,
        )

        health = get_host_health()
        if health is None:
            return

        import config as _cfg

        _db = self._db_path or _cfg.DB_PATH

        # One-time deprecation log for the removed host_swap_warn_pct config key
        if _cfg._HOST_SWAP_WARN_PCT_EXPLICIT and not getattr(
            self, "_deprecated_swap_logged", False
        ):
            log.warning(
                "config_key_deprecated",
                key="host_swap_warn_pct",
                replacement="host_mem_psi_warn_pct",
            )
            self._deprecated_swap_logged = True  # type: ignore[attr-defined]

        last_boot_ts = await asyncio.to_thread(self._read_last_boot_ts, _db)

        # When boot_ts changes, reset the OOM kill baseline so the new kernel's
        # counter is not compared against the previous boot's counter.
        _boot_changed = (
            health.boot_ts is not None
            and last_boot_ts is not None
            and abs(health.boot_ts - last_boot_ts) > 30.0
        )
        if _boot_changed:
            await asyncio.to_thread(self._write_oom_kill_total, _db, None)

        oom_kill_prev = await asyncio.to_thread(self._read_oom_kill_total, _db)

        _window_s = float(_cfg.PUEO_ACTION_REBOOT_WINDOW_MINUTES) * 60.0
        pueo_reboot_recent, _pueo_action_detail = await asyncio.to_thread(
            self._check_pueo_reboot_recent, _db, _window_s
        )
        known_repair_uuids = await asyncio.to_thread(self._load_known_repair_uuids, _db)

        findings = evaluate_host_health(
            health=health,
            status=status,
            last_boot_ts=last_boot_ts,
            pueo_reboot_recent=pueo_reboot_recent,
            known_repair_uuids=known_repair_uuids,
            disk_life_warn_pct=_cfg.HOST_DISK_LIFE_WARN_PCT,
            mem_warn_mb=self._mem_warn_mb,
            mem_psi_warn_pct=_cfg.HOST_MEM_PSI_WARN_PCT,
            oom_kill_prev=oom_kill_prev,
        )

        # When boot_ts changed and a Pueo action caused it, write an expected-reboot
        # timeline event so the review shows context; the unexpected_reboot finding
        # is already absent (pueo_reboot_recent=True suppresses it in evaluate).
        if (
            pueo_reboot_recent
            and _pueo_action_detail
            and health.boot_ts is not None
            and last_boot_ts is not None
            and abs(health.boot_ts - last_boot_ts) > 30.0
        ):
            try:
                from utils.core.timeline import write_timeline_event

                await asyncio.to_thread(
                    write_timeline_event,
                    "INFO",
                    "resource",
                    f"Expected reboot after {_pueo_action_detail}",
                    {"boot_ts": health.boot_ts},
                )
            except Exception:  # nosec B110
                pass

        # A host reboot restarts HA too; the device availability poll holds
        # transitions for a settle window after it.
        if _boot_changed:
            from utils.ha.device_availability import record_ha_start

            assert (
                health.boot_ts is not None
            )  # nosec B101 — guaranteed by _boot_changed
            await asyncio.to_thread(record_ha_start, _db, health.boot_ts)

        # Persist current boot_ts so future polls can detect changes
        if health.boot_ts is not None:
            await asyncio.to_thread(self._write_last_boot_ts, _db, health.boot_ts)

        # Persist the current OOM kill total so the next poll can compute a delta
        if health.oom_kill_total is not None:
            await asyncio.to_thread(
                self._write_oom_kill_total, _db, health.oom_kill_total
            )

        # --- Confirm/clear hysteresis counters ---
        # memory_low and memory_pressure WARN require HOST_HEALTH_CONFIRM_POLLS consecutive
        # polls before firing and the same number of absent polls before clearing.
        # HIGH/CRITICAL findings and all other kinds fire and clear immediately.
        _CONFIRM_KINDS = frozenset({"memory_low", "memory_pressure"})
        confirm_polls = _cfg.HOST_HEALTH_CONFIRM_POLLS

        active_keys = {f.key for f in findings}

        # Reset clear-since timer for recurring kinds that have come back as active.
        for _rk in list(self._host_clear_since):
            if _rk in active_keys:
                self._host_clear_since.pop(_rk, None)

        for finding in findings:
            self._host_key_kinds[finding.key] = finding.kind
            self._host_confirm_counts[finding.key] = (
                self._host_confirm_counts.get(finding.key, 0) + 1
            )
            self._host_absent_counts[finding.key] = 0

        for key in list(set(self._host_confirm_counts) | set(self._host_absent_counts)):
            if key not in active_keys:
                self._host_absent_counts[key] = self._host_absent_counts.get(key, 0) + 1
                self._host_confirm_counts[key] = 0

        # Findings ready to fire: confirm kinds need N polls; HIGH bypasses the wait
        ready_findings = []
        for finding in findings:
            if finding.kind in _CONFIRM_KINDS and finding.severity not in (
                "HIGH",
                "CRITICAL",
            ):
                if self._host_confirm_counts.get(finding.key, 0) >= confirm_polls:
                    ready_findings.append(finding)
            else:
                ready_findings.append(finding)

        ready_active_keys = {f.key for f in ready_findings}

        # Fire for each new ready finding; recurring kinds may re-investigate after
        # HOST_HEALTH_REINVESTIGATE_HOURS even when already in _alerted_host.
        for finding in ready_findings:
            already_alerted = finding.key in self._alerted_host
            if already_alerted:
                if not _is_recurring_host_kind(finding.kind):
                    continue
                # Recurring kind: check if re-investigation window has elapsed.
                last_inv = await asyncio.to_thread(
                    self._read_last_investigated, _db, finding.key
                )
                window_s = float(_cfg.HOST_HEALTH_REINVESTIGATE_HOURS) * 3600.0
                severity_rose = _SEVERITY_ORDER.get(
                    finding.severity, 1
                ) > _SEVERITY_ORDER.get(
                    self._host_key_severity.get(finding.key, "WARN"), 1
                )
                new_oom = bool(finding.evidence.get("oom_kill_delta"))
                if (
                    last_inv is not None
                    and (time.time() - last_inv) < window_s
                    and not severity_rose
                    and not new_oom
                ):
                    # Suppress: bump recurrence count, update living card in place.
                    _now_sup = time.time()
                    recs_sup = await asyncio.to_thread(
                        self._read_recurrences, _db, finding.key
                    )
                    recs_sup = [t for t in recs_sup if _now_sup - t < 7 * 86400]
                    recs_sup.append(_now_sup)
                    await asyncio.to_thread(
                        self._write_recurrences, _db, finding.key, recs_sup
                    )
                    from utils.hitl.hitl_tracker import stable_nid as _snid_sup

                    await asyncio.to_thread(
                        _update_card_recurrence,
                        _cfg.NOTIFY_WATCH_DIR,
                        _snid_sup(f"host_health:{finding.key}"),
                        len(recs_sup),
                        _now_sup,
                    )
                    log.info(
                        "host_health_recurrence_suppressed",
                        finding_key=finding.key,
                        recurrence_count=len(recs_sup),
                        window_hours=_cfg.HOST_HEALTH_REINVESTIGATE_HOURS,
                    )
                    continue
                # Window elapsed or severity rose or new OOM: fall through to re-investigate.

            import sqlite3 as _sqlite3

            from utils.disk.host_health import compute_finding_fingerprint
            from utils.hitl.hitl_tracker import (
                get_known_issue_note,
                mark_card_resolved as _resolve,
                should_send_card as _ssc,
            )

            # Fingerprint-based re-investigation: if evidence changed since
            # the user last acknowledged an informational finding, clear the
            # Known Issue so a fresh investigation fires.
            _fp = compute_finding_fingerprint(finding)
            if _fp is not None:
                with _sqlite3.connect(_db) as _fp_conn:
                    _stored = get_known_issue_note(
                        _fp_conn, f"host_health:{finding.key}"
                    )
                    if _stored is not None and _stored != _fp:
                        _resolve(_fp_conn, f"host_health:{finding.key}")
                        self._alerted_host.discard(finding.key)

            with _sqlite3.connect(_db) as _ssc_conn:
                # For recurring re-investigation after window, bypass the pending-card
                # check (the card is intentionally still open).
                allowed = _ssc(
                    _ssc_conn,
                    f"host_health:{finding.key}",
                    skip_pending_check=already_alerted,
                )
                in_backoff = not _ssc(_ssc_conn, f"host_health_backoff:{finding.key}")
            if not allowed:
                self._alerted_host.add(finding.key)
                continue
            if in_backoff:
                continue

            if _cfg.HOST_HEALTH_INVESTIGATION_ENABLED and self._llm_client is not None:
                await self._submit_host_health_investigation(finding, _db, _cfg)
            else:
                await self._send_host_health_notification_fallback(finding, _db)

            # Record investigation timestamp and append to recurrences for the history
            # block injected into the next session.
            _fire_ts = time.time()
            await asyncio.to_thread(
                self._write_last_investigated, _db, finding.key, _fire_ts
            )
            recs_fire = await asyncio.to_thread(
                self._read_recurrences, _db, finding.key
            )
            recs_fire = [t for t in recs_fire if _fire_ts - t < 7 * 86400]
            recs_fire.append(_fire_ts)
            await asyncio.to_thread(
                self._write_recurrences, _db, finding.key, recs_fire
            )

            self._host_key_severity[finding.key] = finding.severity
            self._alerted_host.add(finding.key)

        # Resolve cleared findings — confirm kinds need N absent polls; others clear immediately
        cleared_keys: set[str] = set()
        for key in list(self._alerted_host):
            if key in active_keys:
                continue
            kind = self._host_key_kinds.get(key, "")
            severity = self._host_key_severity.get(key, "WARN")
            if (
                kind in _CONFIRM_KINDS
                and severity not in ("HIGH", "CRITICAL")
                and self._host_absent_counts.get(key, 0) < confirm_polls
            ):
                continue  # not yet absent long enough
            cleared_keys.add(key)

        _reinvestigate_window_s = float(_cfg.HOST_HEALTH_REINVESTIGATE_HOURS) * 3600.0

        # Track "fully cleared" keys — those resolved now (after any recurrence delay).
        fully_cleared_keys: set[str] = set()
        for key in cleared_keys:
            kind = self._host_key_kinds.get(key, "")
            severity = self._host_key_severity.get(key, "WARN")
            if _is_recurring_host_kind(kind) and severity not in ("HIGH", "CRITICAL"):
                # Card stays open until the finding has been absent for the full window.
                if key not in self._host_clear_since:
                    self._host_clear_since[key] = time.time()
                if time.time() - self._host_clear_since[key] < _reinvestigate_window_s:
                    continue  # still within window — do not resolve yet
            fully_cleared_keys.add(key)

        for key in fully_cleared_keys:
            import sqlite3 as _sqlite3

            from utils.hitl.hitl_tracker import mark_card_resolved as _mcr

            with _sqlite3.connect(_db) as _mc_conn:
                _mcr(_mc_conn, f"host_health:{key}")
            try:
                from utils.core.timeline import write_timeline_event

                write_timeline_event(
                    "INFO",
                    "resource",
                    f"Host health alert cleared: {key}",
                    {"key": key, "resolution": "cleared"},
                )
            except Exception:  # nosec B110
                pass
            self._alerted_host.discard(key)
            self._host_clear_since.pop(key, None)

        # A cleared condition verifies a session only through its prediction or
        # a Pueo action (ADR 050); an aged-out finding proves nothing.
        try:
            await verify_host_health_sessions(
                _db,
                time.time(),
                cleared=fully_cleared_keys,
                active=ready_active_keys & self._alerted_host,
                knowledge_store=self._knowledge_store,
                llm_client=self._llm_client,
            )
        except Exception as exc:  # nosec B110
            log.warning("host_health_verification_failed", error=str(exc))

    async def _submit_host_health_investigation(
        self,
        finding: "HostHealthFinding",
        db_path: str,
        cfg: Any,
    ) -> None:
        """Queue a WorkItem that calls run_host_health_investigation for this finding."""
        from utils.agent.work_queue import (
            PRIORITY_NORMAL,
            WorkItem,
            get_work_queue_or_none,
        )
        from utils.disk.host_health_investigation import (
            load_recurrence_history,
            run_host_health_investigation,
        )

        _self = self
        _finding = finding
        _db = db_path
        _rec_history = await asyncio.to_thread(
            load_recurrence_history, db_path, finding.key
        )

        async def _coro() -> None:
            await run_host_health_investigation(
                finding=_finding,
                notifier=_self._notifier,
                db_path=_db,
                llm_client=_self._llm_client,
                knowledge_store=_self._knowledge_store,
                ha_rest_client=_self._rest_client,
                ssh_client=None,
                recurrence_history=_rec_history,
            )

        _wq = get_work_queue_or_none()
        if _wq is not None:
            await _wq.submit(
                WorkItem(
                    priority=PRIORITY_NORMAL,
                    activity_type="host_health",
                    description=f"Host health investigation: {finding.kind}",
                    dedup_key=f"host_health:{finding.key}",
                    suppress_while_running=frozenset(),
                    coro_factory=_coro,
                )
            )
        else:
            await _coro()

    async def _send_host_health_notification_fallback(
        self,
        finding: "HostHealthFinding",
        db_path: str,
    ) -> None:
        """Send a plain notification when investigation is disabled or no LLM is available."""
        import sqlite3 as _sqlite3

        import config as _cfg
        from utils.hitl.card_types import CARD_TYPE_HOST_HEALTH
        from utils.hitl.hitl_tracker import mark_card_sent, stable_nid

        card_key = f"host_health:{finding.key}"
        evidence_text = "; ".join(
            f"{k}={v}" for k, v in finding.evidence.items() if v is not None
        )
        body = (
            f"Host health issue detected: {finding.kind} ({finding.severity}).\n"
            f"Evidence: {evidence_text}"
        )
        from utils.agent.tool_executor import _host_health_description

        with _sqlite3.connect(db_path) as _conn:
            mark_card_sent(
                _conn,
                card_key,
                CARD_TYPE_HOST_HEALTH,
                _host_health_description(finding.kind, ""),
            )
        await self._notifier.send(
            subject=f"Pueo WARNING: Host health — {finding.kind}",
            body=body,
            payload={
                "notification_id": stable_nid(card_key),
                "card_type": CARD_TYPE_HOST_HEALTH,
                "suppression_key": card_key,
                "type": "host_health",
                "severity": finding.severity,
                "kind": finding.kind,
                "evidence": finding.evidence,
            },
        )
        log.warning(
            "host_health_notification_fallback",
            kind=finding.kind,
            severity=finding.severity,
        )

    async def _maybe_send_migrate_card(self) -> None:
        """Send CARD_TYPE_NETALERTX_MIGRATE if NAX is on HA and disk is CRITICAL.

        Suppressed when:
        - deploy_target != "ha" (already migrated or Docker target)
        - NAX is not FULLY_OPERATIONAL on HA
        - migrate card already sent (tracked in _alerted)
        """
        if "netalertx_migrate" in self._alerted:
            return
        try:
            import config as _cfg
            from netalertx.installer import get_install_state
            from utils.hitl.card_types import CARD_TYPE_NETALERTX_MIGRATE

            deploy_target = getattr(_cfg, "NETALERTX_DEPLOY_TARGET", "ha")
            if deploy_target != "ha":
                return
            nax_state = get_install_state(_cfg.DB_PATH)
            if nax_state != "FULLY_OPERATIONAL":
                return

            await self._notifier.send(
                subject="Pueo: Consider migrating NetAlertX off HA to free disk space",
                body=(
                    "HA disk is CRITICAL and NetAlertX Full Access is running as an HA add-on. "
                    "Moving NetAlertX to a separate Docker host would reclaim significant disk "
                    "space on HA. Approve to begin the migration sequence."
                ),
                payload={
                    "card_type": CARD_TYPE_NETALERTX_MIGRATE,
                    "severity": "WARNING",
                    "type": "netalertx_migrate",
                    "deploy_target": deploy_target,
                    "nax_state": nax_state,
                    "docker_host_configured": bool(
                        getattr(_cfg, "NETALERTX_DOCKER_HOST", "")
                    ),
                },
            )
            self._alerted.add("netalertx_migrate")
            log.info(
                "netalertx_migrate_card_sent",
                nax_state=nax_state,
                deploy_target=deploy_target,
            )
        except Exception as exc:  # nosec B110 — best-effort advisory card
            log.warning("netalertx_migrate_card_failed", error=str(exc))


# Findings that clear on their own by construction (the reboot ages out of its
# window), so clearing says nothing about the diagnosis.
_TRANSIENT_HOST_KINDS = frozenset({"unexpected_reboot"})


async def verify_host_health_sessions(
    db_path: str,
    now: float,
    cleared: set[str],
    active: set[str],
    knowledge_store: Any = None,
    llm_client: Any = None,
) -> int:
    """Verify host-health sessions from what the poll saw (ADR 050).

    A cleared finding verifies its session when the session's prediction
    holds, or as success when the session itself took an action.  A finding
    still active is checked only against a prediction deadline.  Transient
    kinds are never verified this way.  Returns the number of sessions verified.
    """
    from utils.knowledge.session_verification import (
        PredictionVerdict,
        judge_prediction,
        load_pending_for_subject,
        resolve_prediction,
    )

    resolved = 0
    for key in sorted(cleared | active):
        if key.split(":", 1)[0] in _TRANSIENT_HOST_KINDS:
            continue
        is_cleared = key in cleared
        for pending in await asyncio.to_thread(load_pending_for_subject, db_path, key):
            verdict: Optional[PredictionVerdict]
            if pending.prediction is not None:
                verdict = judge_prediction(
                    pending.prediction,
                    pending.created_ts,
                    now,
                    recovered_at=now if is_cleared else None,
                    actioned=pending.actioned,
                    reloaded=pending.reloaded,
                )
            elif is_cleared and pending.actioned:
                verdict = PredictionVerdict("success")
            else:
                verdict = None
            if verdict is None:
                continue
            await resolve_prediction(
                db_path, pending, verdict, knowledge_store, llm_client
            )
            resolved += 1
    return resolved


# ---------------------------------------------------------------------------
# Helpers for disk investigation + serialization
# ---------------------------------------------------------------------------


def _build_disk_investigation_context(
    status: ResourceStatus,
    disk_free_after_gb: Optional[float],
    auto_summary: Any,  # RecoverySummary | None
    disk_critical_gb: float,
    heuristic: dict,
) -> str:
    """Format current disk state as a context string for the investigation agent."""
    lines = [
        f"Disk free: {status.disk_free_gb:.2f} GB (total: {status.disk_total_gb:.2f} GB)",
        f"Critical threshold: {disk_critical_gb} GB",
    ]
    if disk_free_after_gb is not None:
        still = disk_free_after_gb < disk_critical_gb
        lines.append(
            f"After auto-recovery: {disk_free_after_gb:.2f} GB"
            f" ({'still CRITICAL' if still else 'recovered'})"
        )
    if auto_summary:
        succeeded = [a.message for a in auto_summary.actions if a.success]
        if succeeded:
            lines.append("Auto-recovery steps taken: " + "; ".join(succeeded))
    if heuristic.get("top_consumers"):
        top = ", ".join(
            f"{c['name']} ({c['size_human']})" for c in heuristic["top_consumers"][:4]
        )
        lines.append(f"Top disk consumers: {top}")
    if heuristic.get("addon_persistent"):
        addons = ", ".join(
            f"{a['name']} ({a['size_human']})"
            for a in heuristic["addon_persistent"][:4]
        )
        lines.append(f"Add-on data sizes: {addons}")
    if heuristic.get("needed_mb", 0) > 0:
        lines.append(
            f"Space still needed: {heuristic['needed_mb']:.0f} MB above critical threshold"
        )
    return "\n".join(lines)


def _serialize_analysis(
    report: Any,  # Optional[InvestigationReport]
    heuristic: dict,
    is_fallback: bool,
) -> dict:
    """Merge investigation result (if available) with heuristic context data."""
    if is_fallback or report is None:
        return {**heuristic, "source": "heuristic"}
    return {
        "source": "investigation",
        "text": report.summary,
        "root_causes": report.root_causes,
        "manual_only": report.manual_only,
        "hitl_actions": [
            {
                "name": a.name,
                "description": a.description,
                "estimated_impact": a.estimated_impact,
                "risk_level": a.risk_level,
            }
            for a in report.hitl_actions
        ],
        "knowledge_sources": report.knowledge_sources,
        "confidence": report.confidence,
        "top_consumers": heuristic.get("top_consumers", []),
        "addon_persistent": heuristic.get("addon_persistent", []),
        "hitl_sufficient": len(report.manual_only) == 0,
        "needed_mb": heuristic.get("needed_mb", 0),
    }
