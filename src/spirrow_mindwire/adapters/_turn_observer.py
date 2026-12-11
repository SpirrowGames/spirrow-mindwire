"""Observation-only stall watchdog for the implementer turn (PR-1, observe mode).

T-implementer-long-job-outlives-turn-budget v6 (msg-11888) §1, v5 (msg-11886) §2: before any
automatic stop exists, record what a silence watchdog WOULD have seen, so ``silence_s`` can be
chosen from data (v4 msg-11884 §2). Nothing here stops a turn; the turn ceiling stays the only
stop. The observer sees every message the drain sees and changes none of them: the reply body is
still assembled by ``_drain_reply`` from complete ``AssistantMessage`` blocks only.

What counts as activity (v5 §2): a partial-stream ``content_block_delta`` (also one extending the
same block), a new content block, a new ``AssistantMessage`` block, and a tool_result. Silence is
measured only while no tool_use waits for its result (v6 §1: a foreground wait is bounded by the
ceiling alone); per tool_use the declared ``timeout`` and the time to its tool_result are recorded.
A gap still open when the turn ends without a ResultMessage is reported as ``truncated`` and kept
apart from the closed gaps (v4 §2), never counted as normal.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from typing import Any

from claude_agent_sdk import AssistantMessage, ResultMessage, StreamEvent, UserMessage
from claude_agent_sdk.types import ToolResultBlock, ToolUseBlock

logger = logging.getLogger(__name__)

#: The silence a would-be watchdog is scored against while observing. v4 §2 floors ``silence_s``
#: at 10 minutes; the real value is chosen in PR-2 from the recorded gaps, not from this constant.
OBSERVE_SILENCE_S = 600.0

_ACTIVITY_STREAM_EVENTS = frozenset({"content_block_delta", "content_block_start"})


@dataclass
class _ToolWait:
    name: str
    declared_timeout_ms: Any
    started: float


@dataclass
class TurnObserver:
    """Accumulates the activity timeline of one turn; see the module docstring."""

    clock: Callable[[], float] = time.monotonic
    silence_s: float = OBSERVE_SILENCE_S
    started: float = field(default=-1.0)
    last_activity: float = field(default=-1.0)
    partial_events: int = 0
    max_closed_gap_s: float = 0.0
    would_stall_at_s: float | None = None
    pending: dict[str, _ToolWait] = field(default_factory=dict)
    tool_waits: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        now = self.clock()
        self.started = now
        self.last_activity = now

    def _activity(self) -> None:
        now = self.clock()
        if not self.pending:
            gap = now - self.last_activity
            self.max_closed_gap_s = max(self.max_closed_gap_s, gap)
            if gap >= self.silence_s and self.would_stall_at_s is None:
                self.would_stall_at_s = self.last_activity + self.silence_s - self.started
        self.last_activity = now

    def see(self, msg: Any) -> None:
        if isinstance(msg, StreamEvent):
            if isinstance(msg.event, dict) and msg.event.get("type") in _ACTIVITY_STREAM_EVENTS:
                self.partial_events += 1
                self._activity()
            return
        if isinstance(msg, AssistantMessage):
            self._activity()
            for block in msg.content:
                if isinstance(block, ToolUseBlock):
                    timeout = block.input.get("timeout") if isinstance(block.input, dict) else None
                    self.pending[block.id] = _ToolWait(block.name, timeout, self.clock())
            return
        if isinstance(msg, UserMessage) and isinstance(msg.content, list):
            for block in msg.content:
                if isinstance(block, ToolResultBlock):
                    wait = self.pending.pop(block.tool_use_id, None)
                    if wait is not None:
                        self.tool_waits.append(
                            {
                                "tool": wait.name,
                                "declared_timeout_ms": wait.declared_timeout_ms,
                                "wait_s": round(self.clock() - wait.started, 3),
                            }
                        )
            # A tool_result is activity; the silence clock restarts from it.
            self.last_activity = self.clock()

    def summary(self, *, outcome: str) -> dict[str, Any]:
        """The turn's record. ``outcome`` is ``result`` only when a ResultMessage arrived."""
        now = self.clock()
        open_gap = now - self.last_activity
        truncated = outcome != "result"
        would_stall_at = self.would_stall_at_s
        if would_stall_at is None and not self.pending and open_gap >= self.silence_s:
            would_stall_at = self.last_activity + self.silence_s - self.started
        return {
            "outcome": outcome,
            "elapsed_s": round(now - self.started, 3),
            "partial_events": self.partial_events,
            "max_closed_gap_s": round(self.max_closed_gap_s, 3),
            "open_gap_s": round(open_gap, 3),
            "open_gap_with_tool_pending": bool(self.pending),
            "truncated": truncated,
            "observe_silence_s": self.silence_s,
            "would_stall_at_s": None if would_stall_at is None else round(would_stall_at, 3),
            "tool_waits": self.tool_waits,
            "tools_pending": [
                {"tool": w.name, "declared_timeout_ms": w.declared_timeout_ms}
                for w in self.pending.values()
            ],
        }


class ObservingClient:
    """Pass-through client proxy that shows every received message to a :class:`TurnObserver`."""

    def __init__(self, inner: Any, observer: TurnObserver) -> None:
        self._inner = inner
        self.observer = observer
        self.saw_result = False

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def receive_response(self) -> AsyncIterator[Any]:
        async for msg in self._inner.receive_response():
            self.observer.see(msg)
            if isinstance(msg, ResultMessage):
                self.saw_result = True
            yield msg


def log_turn_observation(summary: dict[str, Any]) -> None:
    """One ``implementer.turn_observation`` line per turn (JSON) for the PR-2 measurement."""
    logger.info("implementer.turn_observation %s", json.dumps(summary, sort_keys=True))


__all__ = [
    "OBSERVE_SILENCE_S",
    "ObservingClient",
    "TurnObserver",
    "log_turn_observation",
]
