"""Observation-only watchdog (T-implementer-long-job-outlives-turn-budget PR-1, v6 msg-11888).

Reproduction cases 1-8 of v4 §2 / v5 §2 as rewritten by v6 §1, scored against the observer's
``would_stall_at_s`` (nothing is stopped in PR-1). Case 6 (the ceiling) is the existing
tests/test_implementer_v12_lifecycle.py::test_deliver_event_raises_turn_timeout_when_drain_hangs.
"""

from __future__ import annotations

from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    StreamEvent,
    TextBlock,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from spirrow_mindwire.adapters._turn_observer import ObservingClient, TurnObserver
from spirrow_mindwire.adapters.claude_code_sdk import _drain_reply

SILENCE = 600.0


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _obs() -> tuple[TurnObserver, _Clock]:
    clock = _Clock()
    return TurnObserver(clock=clock, silence_s=SILENCE), clock


def _delta() -> StreamEvent:
    return StreamEvent(
        uuid="u",
        session_id="s",
        event={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta"}},
    )


def _text(t: str = "x") -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=t)], model="m")


def _tool(tid: str, timeout: Any = None) -> AssistantMessage:
    inp: dict[str, Any] = {"command": "gate"}
    if timeout is not None:
        inp["timeout"] = timeout
    return AssistantMessage(content=[ToolUseBlock(id=tid, name="Bash", input=inp)], model="m")


def _result(tid: str) -> UserMessage:
    return UserMessage(content=[ToolResultBlock(tool_use_id=tid, content="ok")])


def _final() -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s",
        result="ok",
    )


@pytest.mark.parametrize("timeout", [600_000, None])
def test_case_1_2_foreground_wait_is_never_scored_as_a_stall(timeout: Any) -> None:
    """Cases 1-2 (v6): a foreground wait, long or past its timeout, is left to the ceiling."""
    obs, clock = _obs()
    obs.see(_tool("a", timeout))
    clock.now = 3 * SILENCE
    obs.see(_result("a"))
    obs.see(_final())
    s = obs.summary(outcome="result")
    assert s["would_stall_at_s"] is None
    assert s["tool_waits"] == [
        {"tool": "Bash", "declared_timeout_ms": timeout, "wait_s": 3 * SILENCE}
    ]


def test_case_3_untimed_tool_before_a_serial_wait_is_recorded_not_scored() -> None:
    obs, clock = _obs()
    obs.see(
        AssistantMessage(
            content=[
                ToolUseBlock(id="a", name="Read", input={}),
                ToolUseBlock(id="b", name="Bash", input={"timeout": 60_000}),
            ],
            model="m",
        )
    )
    clock.now = 2 * SILENCE
    obs.see(_result("a"))
    clock.now = 2 * SILENCE + 30
    obs.see(_result("b"))
    s = obs.summary(outcome="result")
    assert s["would_stall_at_s"] is None
    assert [w["wait_s"] for w in s["tool_waits"]] == [2 * SILENCE, 2 * SILENCE + 30]


def test_case_4_final_text_then_no_result_is_a_stall_and_truncated() -> None:
    """The v12 hang shape: text out, no tool pending, no ResultMessage."""
    obs, clock = _obs()
    obs.see(_text("done"))
    clock.now = SILENCE + 5
    s = obs.summary(outcome="no_result")
    assert s["would_stall_at_s"] == SILENCE
    assert s["truncated"] is True


def test_case_5_slow_but_progressing_generation_is_not_a_stall() -> None:
    obs, clock = _obs()
    for _ in range(8):  # 40 minutes, a new block every 5
        clock.now += SILENCE / 2
        obs.see(_text())
    obs.see(_final())
    assert obs.summary(outcome="result")["would_stall_at_s"] is None


def test_case_7_deltas_extending_one_block_past_silence_are_not_a_stall() -> None:
    obs, clock = _obs()
    for _ in range(30):
        clock.now += 60
        obs.see(_delta())
    s = obs.summary(outcome="result")
    assert s["would_stall_at_s"] is None
    assert s["partial_events"] == 30


def test_case_8_deltas_that_stop_past_silence_are_a_stall() -> None:
    obs, clock = _obs()
    obs.see(_delta())
    clock.now = SILENCE + 1
    obs.see(_delta())
    s = obs.summary(outcome="result")
    assert s["would_stall_at_s"] == SILENCE
    assert s["max_closed_gap_s"] == SILENCE + 1


class _Client:
    def __init__(self, msgs: list[Any]) -> None:
        self.msgs = msgs

    async def receive_response(self) -> Any:
        for m in self.msgs:
            yield m


@pytest.mark.anyio
async def test_stream_events_do_not_change_the_reply_body() -> None:
    """v5 §2: the body is still built from complete AssistantMessage blocks only."""
    msgs = [_delta(), _text("hello "), _delta(), _text("world"), _final()]
    observing = ObservingClient(_Client(msgs), TurnObserver())
    body = await _drain_reply(observing)
    assert body == "hello world"
    assert observing.saw_result is True
    assert observing.observer.partial_events == 2


def test_d3_turn_clock_block_names_start_and_cutoff_in_utc() -> None:
    from datetime import UTC, datetime

    from spirrow_mindwire.adapters.implementer import _turn_clock_block

    block = _turn_clock_block(datetime(2026, 12, 11, 3, 0, tzinfo=UTC), 1800.0)
    assert "2026-12-11T03:00:00Z" in block
    assert "2026-12-11T03:30:00Z" in block
    assert "Commit and push before" in block
    assert "background job" in block
