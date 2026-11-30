"""LoopSupervisor — wraps monitoring coroutines with health tracking and backoff restart."""

import asyncio
import time
from collections.abc import Callable, Coroutine
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from utils.core.logging import get_logger

if TYPE_CHECKING:
    pass

log = get_logger("supervisor")

_BACKOFF_START = 2.0
_BACKOFF_CAP = 300.0
_HEALTHY_RUN_RESET_SECONDS = (
    600.0  # reset backoff after a run lasting at least this long
)
_SLEEP_CRASH_WINDOW_SECONDS = (
    60.0  # ConnectionLost within this window of a host sleep → WARN
)

# Wall-clock time of the most recent detected host sleep (0 = never seen).
_last_host_sleep_at: float = 0.0

# Shared event bus — kept for backward compatibility; SSE subscribers use the fan-out below.
event_bus: asyncio.Queue = asyncio.Queue(maxsize=1000)

# SSE fan-out: per-connection subscriber queues
_sse_subscribers: list[asyncio.Queue] = []

# Chat SSE fan-out: per-connection subscriber queues (chat_thinking/chat_done/chat_error)
_chat_subscribers: list[asyncio.Queue] = []

# Running supervisor instance (set by main.py supervisor_main; None in standalone dashboard mode)
_supervisor_instance: "LoopSupervisor | None" = None

# Active repair AgentLoop (set when a repair loop starts; cleared when it ends)
_active_repair_loop: Any = None

# Count of concurrent one-shot triage inference calls in flight
_active_triage_count: int = 0

# Count of concurrent chat AgentLoop sessions in flight
_active_chat_count: int = 0

# True while run_rag_refresh() is executing
_rag_refreshing: bool = False

# Count of concurrent non-repair, non-chat AgentLoop sessions in flight
_active_agent_count: int = 0

# Active LLM calls: maps loop_name → model (set by on_llm_call_start, cleared by on_llm_call_done)
_active_llm_calls: dict[str, str] = {}

# Last result from poll_ollama_ps() — cached for the /api/ollama-status endpoint
_ollama_status_cache: dict = {"models": [], "unavailable": False}


def set_active_repair_loop(loop: Any) -> None:
    global _active_repair_loop
    _active_repair_loop = loop


def get_active_repair_loop() -> Any:
    return _active_repair_loop


def increment_active_triage() -> None:
    global _active_triage_count
    _active_triage_count += 1


def decrement_active_triage() -> None:
    global _active_triage_count
    _active_triage_count = max(0, _active_triage_count - 1)


def get_active_triage_count() -> int:
    return _active_triage_count


def increment_active_chat() -> None:
    global _active_chat_count
    _active_chat_count += 1


def decrement_active_chat() -> None:
    global _active_chat_count
    _active_chat_count = max(0, _active_chat_count - 1)


def get_active_chat_count() -> int:
    return _active_chat_count


def set_rag_refreshing(value: bool) -> None:
    global _rag_refreshing
    _rag_refreshing = value


def get_rag_refreshing() -> bool:
    return _rag_refreshing


def increment_active_agent() -> None:
    global _active_agent_count
    _active_agent_count += 1


def decrement_active_agent() -> None:
    global _active_agent_count
    _active_agent_count = max(0, _active_agent_count - 1)


def get_active_agent_count() -> int:
    return _active_agent_count


def set_llm_active(loop_name: str, model: str) -> None:
    """Record that an LLM call is in flight for the named loop."""
    _active_llm_calls[loop_name] = model


def clear_llm_active(loop_name: str) -> None:
    """Clear the in-flight LLM call record for the named loop."""
    _active_llm_calls.pop(loop_name, None)


def get_active_llm_calls() -> dict[str, str]:
    """Return a snapshot of active LLM calls {loop_name: model}."""
    return dict(_active_llm_calls)


def update_ollama_status_cache(status: dict) -> None:
    """Update the cached Ollama status (from the ollama_monitor loop)."""
    global _ollama_status_cache
    _ollama_status_cache = status


def get_ollama_status_cache() -> dict:
    """Return the last known Ollama status."""
    return dict(_ollama_status_cache)


def make_activity_timeline_callback(activity_type: str, trigger: str = "") -> Callable:
    """Return async timeline_callback(tool_name, status_line) emitting agent_step SSE."""

    async def _callback(tool_name: str, status_line: str) -> None:
        try:
            publish_event(
                {
                    "event_type": "agent_step",
                    "tool": tool_name,
                    "status": status_line,
                    "activity": activity_type,
                    "trigger": trigger,
                }
            )
        except Exception:  # nosec B110
            pass

    return _callback


def publish_activity_done(activity_type: str, outcome: str) -> None:
    ev_type = "repair_done" if outcome == "success" else "repair_failed"
    try:
        publish_event(
            {"event_type": ev_type, "outcome": outcome, "activity": activity_type}
        )
    except Exception:  # nosec B110
        pass


def publish_event(event: dict) -> None:
    """Publish an event to the shared bus and all SSE subscriber queues."""
    try:
        event_bus.put_nowait(event)
    except asyncio.QueueFull:
        pass
    for q in list(_sse_subscribers):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


def subscribe() -> asyncio.Queue:
    """Create and register a new SSE subscriber queue. Call unsubscribe() in a finally block."""
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _sse_subscribers.append(q)
    return q


def unsubscribe(q: asyncio.Queue) -> None:
    """Remove a subscriber queue from the fan-out list."""
    try:
        _sse_subscribers.remove(q)
    except ValueError:
        pass


def subscribe_chat() -> asyncio.Queue:
    """Create and register a new chat SSE subscriber queue."""
    q: asyncio.Queue = asyncio.Queue(maxsize=200)
    _chat_subscribers.append(q)
    return q


def unsubscribe_chat(q: asyncio.Queue) -> None:
    """Remove a chat subscriber queue from the fan-out list."""
    try:
        _chat_subscribers.remove(q)
    except ValueError:
        pass


def publish_chat_event(event: dict) -> None:
    """Publish a chat event to all chat SSE subscriber queues (non-blocking)."""
    for q in list(_chat_subscribers):
        try:
            q.put_nowait(event)
        except asyncio.QueueFull:
            pass


def record_host_sleep(t: float | None = None) -> None:
    """Record that the host just woke from sleep.  Called by main.py's dispatcher."""
    global _last_host_sleep_at
    _last_host_sleep_at = t if t is not None else time.time()


def _is_connection_lost(exc: BaseException) -> bool:
    """Return True when *exc* looks like a keepalive / transport-drop ConnectionLost."""
    return type(exc).__name__ == "ConnectionLost" or "Connection lost" in str(exc)


def set_supervisor_instance(sv: "LoopSupervisor") -> None:
    """Register the running supervisor so the dashboard can query loop statuses."""
    global _supervisor_instance
    _supervisor_instance = sv


def get_supervisor_instance() -> "LoopSupervisor | None":
    """Return the running LoopSupervisor, or None if not in supervisor mode."""
    return _supervisor_instance


async def supervised_sleep(name: str, seconds: float) -> None:
    """Sleep for *seconds* while advertising loop idle status to the supervisor.

    Sets status="idle" and next_run before sleeping; restores "running" after.
    Preserves "paused" or "error" if set externally during the sleep.

    Wakes early if wake() is called on the named loop.  A wake that arrives while
    the loop is running (not sleeping) stays latched and fires on the next call here.
    """
    sv = get_supervisor_instance()
    wake_event: asyncio.Event | None = None
    if sv is not None and name in sv._handles:
        st = sv._handles[name]
        st.status = "idle"
        st.next_run = time.time() + seconds
        sv._emit(name)
        wake_event = st.wake_event
    try:
        if wake_event is not None:
            try:
                await asyncio.wait_for(wake_event.wait(), timeout=seconds)
            except asyncio.TimeoutError:
                pass  # normal path: full sleep elapsed
            finally:
                wake_event.clear()
        else:
            await asyncio.sleep(seconds)
    finally:
        sv = get_supervisor_instance()
        if sv is not None and name in sv._handles:
            st = sv._handles[name]
            if st.status == "idle":  # don't overwrite "paused" or "error"
                st.status = "running"
                sv._emit(name)


@dataclass
class LoopStatus:
    name: str
    status: str = (
        "starting"  # starting | running | idle | paused | error | restarting | disabled
    )
    error_count: int = 0
    last_error: str = ""
    last_outcome: str = ""
    last_run: float | None = None
    next_run: float | None = None
    paused: bool = False
    run_now_pending: bool = False
    interval_seconds: int | float | None = None
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)


class LoopSupervisor:
    """Manages named monitoring loops with exception-catching restart and status tracking."""

    def __init__(
        self,
        bus: "asyncio.Queue | None" = None,
        backoff_start: float = _BACKOFF_START,
        backoff_cap: float = _BACKOFF_CAP,
    ) -> None:
        self._bus = bus if bus is not None else event_bus
        self._backoff_start = backoff_start
        self._backoff_cap = backoff_cap
        self._handles: dict[str, LoopStatus] = {}
        self._tasks: dict[str, "asyncio.Task[None]"] = {}
        self._tool_executor: Any = None  # shared ToolExecutor; set by supervisor_main
        self._shutting_down: bool = False

    def start(
        self,
        name: str,
        coro_factory: Callable[[], Coroutine[Any, Any, Any]],
        interval_seconds: int | float | None = None,
    ) -> None:
        """Register and start a named loop. Call from inside a running event loop."""
        status = LoopStatus(name=name, interval_seconds=interval_seconds)
        self._handles[name] = status
        task: asyncio.Task[None] = asyncio.create_task(
            self._run_with_restart(name, coro_factory),
            name=f"pueo_loop_{name}",
        )
        self._tasks[name] = task

    async def _run_with_restart(
        self,
        name: str,
        coro_factory: Callable[[], Coroutine[Any, Any, Any]],
    ) -> None:
        status = self._handles[name]
        delay = self._backoff_start
        _restarted_by_run_now = False
        while True:
            # Emit log outside any except-CancelledError handler to avoid
            # interactions between Python logging and active exceptions.
            if _restarted_by_run_now:
                _restarted_by_run_now = False
                log.info("loop_restarting", loop=name, reason="run_now")

            # --- Paused state: sleep 1 s per tick until resumed ---
            if status.paused:
                if status.status != "paused":
                    status.status = "paused"
                    self._emit(name)
                try:
                    await asyncio.sleep(1.0)
                except asyncio.CancelledError:
                    if self._shutting_down:
                        return  # clean exit during shutdown
                    if status.paused:
                        raise  # shutdown cancel; paused still True → propagate to exit
                    # run_now() cleared paused before cancelling; fall through
                status.run_now_pending = (
                    False  # clear stale flag on paused fall-through
                )
                continue  # re-check status.paused

            # --- Running state ---
            status.status = "running"
            status.last_run = time.time()
            status.last_error = ""
            self._emit(name)
            _iter_start = time.time()
            try:
                await coro_factory()
                break  # Clean return — daemon loops normally run forever
            except asyncio.CancelledError:
                if self._shutting_down:
                    status.status = "disabled"
                    self._emit(name)
                    return  # clean exit during shutdown
                if status.paused:
                    continue  # pause() called while running → enter paused state
                if status.run_now_pending:
                    status.run_now_pending = False
                    _restarted_by_run_now = True
                    continue  # run_now() called while running → restart immediately
                status.status = "disabled"
                self._emit(name)
                return
            except Exception as exc:
                _ran_seconds = time.time() - _iter_start
                status.error_count += 1
                status.last_error = str(exc)
                status.status = "error"
                # Reset backoff when the loop ran healthily for a long time before crashing.
                if _ran_seconds >= _HEALTHY_RUN_RESET_SECONDS:
                    delay = self._backoff_start
                status.next_run = time.time() + delay
                self._emit(name)
                _is_transport_drop = False
                try:
                    from agents.ha_update_manager import (
                        is_ssh_transport_update_in_progress,
                    )

                    if is_ssh_transport_update_in_progress() and _is_connection_lost(
                        exc
                    ):
                        _is_transport_drop = True
                except Exception:  # nosec B110
                    pass
                # ConnectionLost within the sleep-wakeup window is a benign keepalive
                # drop caused by the host sleeping — log at WARN, not ERROR.
                _is_sleep_drop = (
                    not _is_transport_drop
                    and _is_connection_lost(exc)
                    and (time.time() - _last_host_sleep_at)
                    < _SLEEP_CRASH_WINDOW_SECONDS
                )
                if _is_transport_drop:
                    log.info(
                        "expected_transport_drop",
                        loop=name,
                        exc_type=type(exc).__name__,
                        detail="SSH add-on restarting during update — connection drop is expected",
                        restart_in=delay,
                    )
                elif _is_sleep_drop:
                    log.warning(
                        "loop_crashed",
                        loop=name,
                        exc_type=type(exc).__name__,
                        error=str(exc),
                        restart_in=delay,
                        cause="host_sleep",
                    )
                    try:
                        from utils.core.timeline import write_timeline_event

                        write_timeline_event(
                            "WARN",
                            "loop_crash",
                            f"Loop '{name}' dropped after host sleep — restarting in {delay:.0f}s: {type(exc).__name__}: {exc}",
                            {
                                "loop": name,
                                "exc_type": type(exc).__name__,
                                "error": str(exc),
                                "restart_in": delay,
                                "cause": "host_sleep",
                            },
                        )
                    except Exception:  # nosec B110
                        pass
                else:
                    log.error(
                        "loop_crashed",
                        loop=name,
                        exc_type=type(exc).__name__,
                        error=str(exc),
                        restart_in=delay,
                    )
                    try:
                        from utils.core.timeline import write_timeline_event

                        write_timeline_event(
                            "ERROR",
                            "loop_crash",
                            f"Loop '{name}' crashed — restarting in {delay:.0f}s: {type(exc).__name__}: {exc}",
                            {
                                "loop": name,
                                "exc_type": type(exc).__name__,
                                "error": str(exc),
                                "restart_in": delay,
                            },
                        )
                    except Exception:  # nosec B110
                        pass
                try:
                    await asyncio.sleep(delay)
                except asyncio.CancelledError:
                    if self._shutting_down:
                        return  # clean exit during shutdown
                    if status.paused:
                        continue  # pause() during backoff → paused state
                    if status.run_now_pending:
                        status.run_now_pending = False
                        _restarted_by_run_now = True
                        continue  # run_now() during backoff → restart immediately
                    return  # clean cancel during backoff
                delay = min(delay * 2, self._backoff_cap)

    def _emit(self, name: str) -> None:
        status = self._handles[name]
        event = {
            "event_type": "loop_status",
            "loop": name,
            "status": status.status,
            "error_count": status.error_count,
            "last_error": status.last_error,
            "last_outcome": status.last_outcome,
            "last_run": status.last_run,
            "next_run": status.next_run,
            "paused": status.paused,
            "interval_seconds": status.interval_seconds,
        }
        # Write to self._bus (may be a test-injected queue distinct from event_bus)
        if self._bus is not event_bus:
            try:
                self._bus.put_nowait(event)
            except asyncio.QueueFull:
                pass
        # publish_event handles the module-level bus + all SSE subscriber queues
        publish_event(event)

    def pause(self, name: str) -> None:
        """Pause a loop by name. If the loop has already started running, its task is
        cancelled so it enters the paused-sleep branch on the next restart. Tasks that
        have not yet run ('starting' status) are NOT cancelled — they will see
        status.paused=True when they first execute and enter the paused branch naturally.
        Cancelling an unstarted task leaves a pending CancelledError that fires in the
        first asyncio.sleep(1) of the paused branch; since paused is still True at that
        point the handler re-raises, killing the task permanently."""
        if self._shutting_down:
            return
        status = self._handles[name]  # raises KeyError if unknown
        if status.paused:
            return
        _was_starting = status.status == "starting"
        status.paused = True
        status.status = "paused"
        self._emit(name)
        if not _was_starting:
            task = self._tasks.get(name)
            if task and not task.done():
                task.cancel()

    def resume(self, name: str) -> None:
        """Resume a paused loop. The next paused-sleep tick will detect paused=False
        and proceed to run the coro."""
        if self._shutting_down:
            return
        status = self._handles[name]  # raises KeyError if unknown
        if not status.paused:
            return
        status.paused = False
        self._emit(name)

    def wake(self, name: str) -> None:
        """Interrupt supervised_sleep for the named loop without cancelling its task.

        Unlike run_now(), a running iteration is never cancelled — the wake is latched
        in the loop's wake_event and fires on the next supervised_sleep call.
        """
        if self._shutting_down:
            return
        status = self._handles.get(name)
        if status is not None:
            status.wake_event.set()

    def run_now(self, name: str) -> None:
        """Run a loop's next iteration immediately, interrupting any sleep or pause.
        If the loop is paused it is also resumed."""
        if self._shutting_down:
            return
        status = self._handles[name]  # raises KeyError if unknown
        status.paused = False
        status.run_now_pending = True
        task = self._tasks.get(name)
        if task and not task.done():
            task.cancel()

    def cancel_all(self) -> None:
        """Cancel all supervised tasks (called on SIGTERM/SIGINT)."""
        self._shutting_down = True
        for task in self._tasks.values():
            task.cancel()

    def is_shutting_down(self) -> bool:
        return self._shutting_down

    def touch(self, name: str, outcome: str = "") -> None:
        """Update last_run to now after a loop completes one work cycle.

        Call this at the end of each internal iteration in a long-running loop
        so the Overview page shows when meaningful work last happened, not just
        when the coroutine was first started by the supervisor.

        If interval_seconds is set on the loop, next_run is also updated so
        the frontend can show a countdown for infrequent loops.

        Pass outcome= with a short human-readable summary of what the iteration
        found or did (e.g. "No issues", "3 update(s) available"). Empty string
        preserves the previous outcome so a crash mid-iteration doesn't wipe the
        last good result.
        """
        if name in self._handles:
            status = self._handles[name]
            status.last_run = time.time()
            if status.interval_seconds is not None:
                status.next_run = status.last_run + status.interval_seconds
            if outcome:
                status.last_outcome = outcome
            self._emit(name)

    def get_statuses(self) -> list[LoopStatus]:
        return list(self._handles.values())
