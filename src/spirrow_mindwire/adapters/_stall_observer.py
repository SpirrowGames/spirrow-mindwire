"""Stall watch for the implementer turn.

Thread: T-implementer-long-job-outlives-turn-budget.

PR-1 of design v6 (Bohr msg-11888, Einstein go msg-11889) made this an observer: it records what
a stop rule *would* have read. PR-2 (Bohr msg-15834 / msg-15940, Einstein go msg-15941, ruling
msg-15786) adds :meth:`StallObserver.stall_due`, which the turn's watchdog in
``implementer._run_bounded`` polls: a no-tool-pending silence of at least ``silence_s`` (600 s)
stops the turn through the same cancel path as the turn ceiling. The watchdog reads this
observer's activity and pending-tool state; it keeps none of its own (msg-15940, Obj-10-1).

What it reads, per v6 §1 / v5 §2:

* **Activity while no tool is pending** — a new content block (an ``AssistantMessage`` block not
  seen before, keyed by ``message_id`` + position + content, so a repeated block counts once and
  the same text in a different message counts again) or a partial-stream delta
  (``StreamEvent`` with ``content_block_delta`` / ``content_block_start``, which needs
  ``include_partial_messages=True``). A gap between two such arrivals with no pending tool is a
  *silence*; a silence of at least ``silence_s`` is logged as ``would_stop=true``.
* **Foreground tool waits** — per ``tool_use_id``: the tool name, the ``timeout`` the input
  declared (Bash only; ``None`` when absent) and how long the ``tool_result`` took. The v6 rule is
  that a pending tool is bounded by the turn ceiling only, so these waits are recorded, never
  judged.
* **Auth route** — ``apiKeySource`` from the ``init`` system message, and whether the spawn
  environment carries ``ANTHROPIC_API_KEY`` (v4 §5: D4 / PR-2 are not switched on until this
  shows a subscription route).
* **Truncation** — the gap still open when the turn ends is reported with ``censored=true`` when
  the turn did not end on a ``ResultMessage`` (a timed-out turn), and is kept out of the
  uncensored maximum (v4 §2 / Obj-3-3).

Job CPU / I/O is recorded by :func:`job_activity_fields` as reference only (v4 §1, Obj-3-2): it
never resets a silence.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from claude_agent_sdk import AssistantMessage, ResultMessage, SystemMessage, UserMessage
from claude_agent_sdk.types import StreamEvent, ToolResultBlock, ToolUseBlock

logger = logging.getLogger(__name__)

#: Silence threshold for ``would_stop`` and for the PR-2 stop. msg-14466 DECIDED set it to 600 s:
#: the measured uncensored maximum was 12.5 s (msg-14297 §2), 2x that is under the 10 min floor.
DEFAULT_OBSERVE_SILENCE_S = 600.0

#: Stream events that count as generation activity (the same block growing counts — Obj-4-2).
_ACTIVITY_STREAM_EVENTS = frozenset({"content_block_delta", "content_block_start"})


@dataclass
class _PendingTool:
    name: str
    declared_timeout_ms: int | None
    started: float


@dataclass
class StallObserver:
    """Feed every message of one turn's stream to :meth:`observe`; call :meth:`close` once."""

    silence_s: float = DEFAULT_OBSERVE_SILENCE_S
    clock: Callable[[], float] = time.monotonic
    log: logging.Logger = logger
    session: str = ""
    _last_activity: float | None = None
    _pending: dict[str, _PendingTool] = field(default_factory=dict)
    _seen_blocks: set[tuple[str, int, str]] = field(default_factory=set)
    max_silence_s: float = 0.0
    would_stop: bool = False
    partial_events_seen: int = 0
    tool_waits: list[tuple[str, str, int | None, float]] = field(default_factory=list)
    api_key_source: str | None = None
    closed: bool = False
    #: What the last activity was (``start`` / ``stream`` / ``block`` / ``tool_use`` /
    #: ``tool_result`` / ``result``), for the ``implementer.stall_stop`` line.
    last_event: str = ""

    def start(self) -> None:
        """Mark the turn start (the prompt was sent): the first silence is measured from here."""
        self._last_activity = self.clock()
        self.last_event = "start"

    def stall_due(self) -> float | None:
        """The open silence, in seconds, when it has reached ``silence_s``; else ``None``.

        Read by the turn watchdog. ``None`` while a tool is pending (a tool wait is bounded by
        the turn ceiling only, v6), before :meth:`start`, and after :meth:`close` (the turn has
        already ended one way; the stop is decided once). The silence restarts when the last
        pending tool answers, so a long tool wait that just ended is not a silence. Pinned by
        tests/test_implementer_stall_observer.py::test_stall_due_not_right_after_long_tool_wait,
        ::test_stall_due_waits_for_every_parallel_tool,
        ::test_stall_due_counts_from_start_without_activity
        and ::test_stall_due_none_after_close.
        """
        if self.closed or self._pending or self._last_activity is None:
            return None
        gap = self.clock() - self._last_activity
        return gap if gap >= self.silence_s else None

    def record_stall_stop(self, silence_s: float) -> None:
        """Log the ``implementer.stall_stop`` line. Never raises.

        The turn watchdog calls it at the moment it commits to the stall stop, before the cancel
        is confirmed, so the line is written even when an ignored cancel ends the process on the
        shutdown-unconfirmed (exit 7) path (PR #810 Obj-1-1). Pinned by
        tests/test_implementer_stall_observer.py::test_stall_stop_unconfirmed_cancel_takes_exit_path.
        """
        with contextlib.suppress(Exception):
            self.log.warning(
                "implementer.stall_stop silence_s=%.1f threshold_s=%.1f last_event=%s session=%s",
                silence_s,
                self.silence_s,
                self.last_event or "none",
                self.session,
            )

    def _gap(self, now: float) -> None:
        if self._last_activity is None or self._pending:
            return
        gap = now - self._last_activity
        if gap > self.max_silence_s:
            self.max_silence_s = gap
        if gap >= self.silence_s:
            self.would_stop = True
            self.log.info(
                "implementer.stall_watch silence_s=%.1f threshold_s=%.1f would_stop=true "
                "censored=false session=%s",
                gap,
                self.silence_s,
                self.session,
            )

    def _activity(self, now: float, kind: str) -> None:
        self._gap(now)
        self._last_activity = now
        self.last_event = kind

    def observe(self, msg: Any) -> None:
        """Record one stream message. Never raises: an observer must not break the turn.

        After :meth:`close` it records nothing: what streams during cancellation grace past the
        cutoff is not part of the measurement (PR #713 Obj-1-3), pinned by
        tests/test_implementer_stall_observer.py::test_observation_frozen_after_close.
        """
        if self.closed:
            return
        try:
            self._observe(msg)
        except Exception:  # pragma: no cover - defensive
            self.log.debug("implementer.stall_watch observe failed", exc_info=True)

    def _observe(self, msg: Any) -> None:
        now = self.clock()
        if isinstance(msg, StreamEvent):
            event = msg.event if isinstance(msg.event, Mapping) else {}
            if event.get("type") in _ACTIVITY_STREAM_EVENTS:
                self.partial_events_seen += 1
                self._activity(now, "stream")
            return
        if isinstance(msg, SystemMessage):
            if msg.subtype == "init" and isinstance(msg.data, Mapping):
                source = msg.data.get("apiKeySource")
                self.api_key_source = None if source is None else str(source)
                self.log.info(
                    "implementer.auth api_key_source=%s session=%s",
                    self.api_key_source,
                    self.session,
                )
            return
        if isinstance(msg, AssistantMessage):
            key_root = str(msg.message_id or msg.uuid or id(msg))
            new = False
            # The classification of the last new block, carried through the post-loop update so
            # that update does not overwrite ``tool_use`` with ``block`` (PR #810 Obj-1-2), pinned
            # by tests/test_implementer_stall_observer.py::test_last_event_keeps_tool_use.
            last_kind = "block"
            for index, block in enumerate(msg.content):
                key = (key_root, index, repr(block))
                if key in self._seen_blocks:
                    continue
                self._seen_blocks.add(key)
                new = True
                last_kind = "block"
                if isinstance(block, ToolUseBlock):
                    # Activity first: the gap before this tool_use is a no-tool-pending gap.
                    self._activity(now, "tool_use")
                    self._pending[block.id] = _PendingTool(
                        name=block.name,
                        declared_timeout_ms=_declared_timeout_ms(block),
                        started=now,
                    )
                    last_kind = "tool_use"
                    continue
            if new:
                self._activity(now, last_kind)
            return
        if isinstance(msg, UserMessage) and isinstance(msg.content, list):
            for block in msg.content:
                if isinstance(block, ToolResultBlock) and block.tool_use_id in self._pending:
                    tool = self._pending.pop(block.tool_use_id)
                    waited = now - tool.started
                    self.tool_waits.append(
                        (block.tool_use_id, tool.name, tool.declared_timeout_ms, waited)
                    )
                    self.log.info(
                        "implementer.tool_wait tool=%s tool_use_id=%s declared_timeout_ms=%s "
                        "waited_s=%.1f session=%s",
                        tool.name,
                        block.tool_use_id,
                        tool.declared_timeout_ms,
                        waited,
                        self.session,
                    )
                    if not self._pending:
                        # The silence clock restarts when the last pending tool answers.
                        self._last_activity = now
                        self.last_event = "tool_result"
            return
        if isinstance(msg, ResultMessage):
            self._activity(now, "result")

    def close(self, *, completed: bool) -> None:
        """End of turn: log the summary, and the open measurements of a cut-off turn as censored.

        Idempotent. A censored silence is logged only when no tool is pending (silence is
        defined as a no-tool-pending gap); each still-pending tool gets its own censored
        ``tool_wait`` line instead (PR #713 Obj-1-5), pinned by
        tests/test_implementer_stall_observer.py::test_censored_pending_tool_is_a_wait_not_silence.
        """
        if self.closed:
            return
        self.closed = True
        now = self.clock()
        censored = not completed
        if censored and self._pending:
            for tool_use_id, tool in self._pending.items():
                self.log.info(
                    "implementer.tool_wait tool=%s tool_use_id=%s declared_timeout_ms=%s "
                    "waited_s=%.1f censored=true session=%s",
                    tool.name,
                    tool_use_id,
                    tool.declared_timeout_ms,
                    now - tool.started,
                    self.session,
                )
        elif censored and self._last_activity is not None:
            open_gap = now - self._last_activity
            self.log.info(
                "implementer.stall_watch silence_s=%.1f threshold_s=%.1f would_stop=%s "
                "censored=true pending_tools=0 session=%s",
                open_gap,
                self.silence_s,
                "true" if open_gap >= self.silence_s else "false",
                self.session,
            )
        self.log.info(
            "implementer.stall_watch_summary completed=%s max_silence_s=%.1f would_stop=%s "
            "partial_events=%d tool_waits=%d pending_tools=%d session=%s",
            "true" if completed else "false",
            self.max_silence_s,
            "true" if self.would_stop else "false",
            self.partial_events_seen,
            len(self.tool_waits),
            len(self._pending),
            self.session,
        )


def _declared_timeout_ms(block: ToolUseBlock) -> int | None:
    """The ``timeout`` a Bash call declared, in ms; ``None`` for other tools or when absent."""
    if block.name != "Bash" or not isinstance(block.input, Mapping):
        return None
    raw = block.input.get("timeout")
    if isinstance(raw, bool) or not isinstance(raw, int | float):
        return None
    return int(raw)


def job_activity_fields(job_handle: Any) -> dict[str, int] | None:
    """Job CPU / I/O counters for the log, or ``None`` when unreadable (reference only, v4 §1)."""
    if job_handle is None:
        return None
    try:
        import win32job

        info = win32job.QueryInformationJobObject(
            job_handle, win32job.JobObjectBasicAndIoAccountingInformation
        )
        return job_activity_from_info(info)
    except Exception:
        logger.debug("implementer.job_activity unreadable", exc_info=True)
        return None


def job_activity_from_info(info: Mapping[str, Any]) -> dict[str, int]:
    """Convert pywin32's ``JobObjectBasicAndIoAccountingInformation`` dict to log counters.

    pywin32 returns ``{"BasicInfo": {...}, "IoInfo": {...}}`` with plain ``int`` values; the
    CPU times are in 100 ns units. A missing key raises (no silent zero), and the caller turns
    that into "unreadable". Pinned by
    tests/test_implementer_stall_observer.py::test_job_activity_from_pywin32_shape.
    """
    acct = info["BasicInfo"]
    io = info["IoInfo"]
    return {
        "cpu_user_100ns": int(acct["TotalUserTime"]),
        "cpu_kernel_100ns": int(acct["TotalKernelTime"]),
        "io_ops": int(io["ReadOperationCount"])
        + int(io["WriteOperationCount"])
        + int(io["OtherOperationCount"]),
        "active_processes": int(acct["ActiveProcesses"]),
    }


def spawn_env_has_api_key(env: Mapping[str, str]) -> bool:
    """Does the env the CLI is spawned with carry a non-empty ``ANTHROPIC_API_KEY``? (v4 §5)."""
    return bool(env.get("ANTHROPIC_API_KEY", "").strip())
