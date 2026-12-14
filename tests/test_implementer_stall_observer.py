"""Observation-only stall watch, D3 deadline block and D4 control-line repair (PR-1).

T-implementer-long-job-outlives-turn-budget design v6 (Bohr msg-11888, Einstein go msg-11889),
built on v4 (msg-11884) and v5 (msg-11886). Cases 1-8 are v6's reproduction list:

1. a normal long foreground wait is not marked;
2. a foreground wait past its declared timeout is not marked either (ceiling only, Obj-5-1);
3. a serial wait behind a tool without a timeout is not marked, and each wait is recorded;
4. silence after the final text with nothing pending is marked ``would_stop``;
5. slow but progressing generation is not marked;
6. a turn cut by the ceiling reports its open gap as censored, outside the uncensored max;
7. the same block growing by deltas past ``silence_s`` is not marked (Obj-4-2);
8. deltas that stop for ``silence_s`` are marked.
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    ResultMessage,
    SystemMessage,
    TextBlock,
    UserMessage,
)
from claude_agent_sdk.types import StreamEvent, ToolResultBlock, ToolUseBlock
from test_implementer_v12_lifecycle import (
    _OBLIGATIONS,
    _ctx,
    _event,
    _factory,
    _FakeClient,
    _FakeJobModule,
    _thread_ref,
)

from spirrow_mindwire.adapters import implementer as impl
from spirrow_mindwire.adapters._stall_observer import StallObserver, spawn_env_has_api_key
from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter
from spirrow_mindwire.value_objects import ReplyDraft, Role

SILENCE = 600.0


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def _observer() -> tuple[StallObserver, _Clock]:
    clock = _Clock()
    obs = StallObserver(silence_s=SILENCE, clock=clock, session="s")
    obs.start()
    return obs, clock


def _text(text: str, mid: str = "m1") -> AssistantMessage:
    return AssistantMessage(content=[TextBlock(text=text)], model="m", message_id=mid)


def _tool(tid: str, name: str = "Bash", timeout: int | None = None) -> Any:
    tool_input: dict[str, Any] = {"command": "x"}
    if timeout is not None:
        tool_input["timeout"] = timeout
    return ToolUseBlock(id=tid, name=name, input=tool_input)


def _result_of(*tids: str) -> UserMessage:
    return UserMessage(content=[ToolResultBlock(tool_use_id=t, content="ok") for t in tids])


def _delta() -> StreamEvent:
    return StreamEvent(
        uuid="u",
        session_id="s",
        event={"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta"}},
    )


def _final() -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="t",
        stop_reason="end_turn",
        result="ok",
    )


def _feed(obs: StallObserver, clock: _Clock, steps: list[tuple[float, Any]]) -> None:
    for at, msg in steps:
        clock.now = at
        obs.observe(msg)


def test_case1_normal_long_foreground_wait_not_marked() -> None:
    obs, clock = _observer()
    call = AssistantMessage(content=[_tool("b1", timeout=600_000)], model="m", message_id="m1")
    _feed(obs, clock, [(1.0, call), (541.0, _result_of("b1")), (542.0, _text("done", "m2"))])
    obs.close(completed=True)
    assert obs.would_stop is False
    assert obs.tool_waits == [("b1", "Bash", 600_000, 540.0)]


def test_case2_wait_past_declared_timeout_is_recorded_not_marked() -> None:
    obs, clock = _observer()
    call = AssistantMessage(content=[_tool("b1", timeout=60_000)], model="m", message_id="m1")
    _feed(obs, clock, [(1.0, call), (1801.0, _result_of("b1")), (1802.0, _final())])
    obs.close(completed=True)
    assert obs.would_stop is False
    assert obs.tool_waits[0][2:] == (60_000, 1800.0)


def test_case3_serial_wait_behind_timeoutless_tool_not_marked() -> None:
    obs, clock = _observer()
    call = AssistantMessage(
        content=[_tool("r1", name="Read"), _tool("b2", timeout=60_000)], model="m", message_id="m1"
    )
    _feed(
        obs,
        clock,
        [(1.0, call), (1200.0, _result_of("r1")), (1300.0, _result_of("b2")), (1301.0, _final())],
    )
    obs.close(completed=True)
    assert obs.would_stop is False
    assert [(t, n, d) for t, n, d, _ in obs.tool_waits] == [
        ("r1", "Read", None),
        ("b2", "Bash", 60_000),
    ]


def test_case4_silence_after_final_text_is_marked(caplog: pytest.LogCaptureFixture) -> None:
    obs, clock = _observer()
    with caplog.at_level(logging.INFO):
        _feed(obs, clock, [(5.0, _text("final answer")), (5.0 + SILENCE + 1, _final())])
        obs.close(completed=True)
    assert obs.would_stop is True
    assert "would_stop=true censored=false" in caplog.text


def test_case5_slow_but_progressing_generation_not_marked() -> None:
    obs, clock = _observer()
    steps = [(300.0 * i, _text(f"part {i}", f"m{i}")) for i in range(1, 11)]
    _feed(obs, clock, [*steps, (3001.0, _final())])
    obs.close(completed=True)
    assert obs.would_stop is False
    assert obs.max_silence_s == pytest.approx(300.0)


def test_case6_ceiling_cut_reports_censored_gap_outside_max(
    caplog: pytest.LogCaptureFixture,
) -> None:
    obs, clock = _observer()
    with caplog.at_level(logging.INFO):
        _feed(obs, clock, [(10.0, _text("working"))])
        clock.now = 1800.0
        obs.close(completed=False)
    assert obs.max_silence_s == pytest.approx(10.0)
    assert obs.would_stop is False
    assert "censored=true" in caplog.text
    assert "completed=false" in caplog.text


def test_case7_same_block_growing_by_deltas_not_marked() -> None:
    obs, clock = _observer()
    steps = [(60.0 * i, _delta()) for i in range(1, 21)]  # 20 min of deltas, one block
    _feed(obs, clock, [*steps, (1201.0, _text("long block")), (1202.0, _final())])
    obs.close(completed=True)
    assert obs.would_stop is False
    assert obs.partial_events_seen == 20


def test_case8_deltas_that_stop_are_marked() -> None:
    obs, clock = _observer()
    _feed(obs, clock, [(60.0, _delta()), (120.0, _delta()), (120.0 + SILENCE + 1, _final())])
    obs.close(completed=True)
    assert obs.would_stop is True


def test_repeated_block_is_not_new_content() -> None:
    obs, clock = _observer()
    same = _text("same", "m1")
    _feed(obs, clock, [(1.0, same), (300.0, same), (1.0 + SILENCE + 1, _final())])
    assert obs.would_stop is True


def test_same_text_in_another_message_is_new_content() -> None:
    obs, clock = _observer()
    _feed(
        obs,
        clock,
        [(1.0, _text("same", "m1")), (400.0, _text("same", "m2")), (800.0, _final())],
    )
    assert obs.would_stop is False


def test_init_api_key_source_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    obs, _clock = _observer()
    with caplog.at_level(logging.INFO):
        obs.observe(SystemMessage(subtype="init", data={"apiKeySource": "none"}))
    assert obs.api_key_source == "none"
    assert "implementer.auth api_key_source=none" in caplog.text


def test_spawn_env_has_api_key() -> None:
    assert spawn_env_has_api_key({"ANTHROPIC_API_KEY": "x"}) is True
    assert spawn_env_has_api_key({"ANTHROPIC_API_KEY": " "}) is False
    assert spawn_env_has_api_key({}) is False


# --------------------------------------------------------------------------- #
# adapter wiring
# --------------------------------------------------------------------------- #


class _RecordingClient(_FakeClient):
    def __init__(self, turns: list[list[Any]]) -> None:
        super().__init__(responses=[])
        self._turns = turns
        self.prompts: list[str] = []

    async def query(self, prompt: str) -> None:
        self.prompts.append(prompt)
        self._responses = self._turns[len(self.prompts) - 1]


def _adapter(tmp_path: Path, client: _FakeClient, **kw: Any) -> ImplementerSdkAdapter:
    ref: list[_FakeClient] = []
    return ImplementerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url="http://lx",
        client_factory=_factory(ref, client),
        spawn_timeout_seconds=5.0,
        turn_timeout_seconds=5.0,
        job_module=_FakeJobModule(),
        **kw,
    )


async def _run(adapter: ImplementerSdkAdapter) -> list[ReplyDraft]:
    captured: list[ReplyDraft] = []
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx(captured))
    await adapter.deliver_event(handle, _event())
    return captured


@pytest.mark.anyio
async def test_partial_events_keep_reply_body(tmp_path: Path) -> None:
    client = _RecordingClient([[_delta(), _text("hello\nNEXT: Bohr"), _delta(), _final()]])
    captured = await _run(_adapter(tmp_path, client))
    assert [d.body for d in captured] == ["hello\nNEXT: Bohr"]


def test_options_enable_partial_messages(tmp_path: Path) -> None:
    adapter = _adapter(tmp_path, _FakeClient(responses=[]))
    assert adapter._make_options().include_partial_messages is True


@pytest.mark.anyio
async def test_prompt_carries_utc_deadline(tmp_path: Path) -> None:
    client = _RecordingClient([[_text("x\nNEXT: Bohr"), _final()]])
    before = datetime.now(UTC)
    await _run(_adapter(tmp_path, client))
    assert "TURN DEADLINE: this turn is cut off at " in client.prompts[0]
    stamp = client.prompts[0].split("cut off at ", 1)[1][:20]
    deadline = datetime.strptime(stamp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)
    assert 0 <= (deadline - before.replace(microsecond=0)).total_seconds() <= 10


@pytest.mark.anyio
async def test_control_line_repair_off_by_default(tmp_path: Path) -> None:
    client = _RecordingClient([[_text("no control line"), _final()]])
    captured = await _run(_adapter(tmp_path, client))
    assert len(client.prompts) == 1
    assert [d.body for d in captured] == ["no control line"]


@pytest.mark.anyio
async def test_control_line_repair_when_switched_on_appends_once(tmp_path: Path) -> None:
    client = _RecordingClient(
        [[_text("work done"), _final()], [_text("NEXT: Bohr", "m9"), _final()]]
    )
    captured = await _run(_adapter(tmp_path, client, control_line_repair=True))
    assert client.prompts[1] == impl.CONTROL_LINE_REPAIR_PROMPT
    assert [d.body for d in captured] == ["work done\n\nNEXT: Bohr"]


@pytest.mark.anyio
async def test_control_line_repair_skipped_when_reply_has_one(tmp_path: Path) -> None:
    client = _RecordingClient([[_text("done\nSTOP: done"), _final()]])
    await _run(_adapter(tmp_path, client, control_line_repair=True))
    assert len(client.prompts) == 1


def test_has_control_line() -> None:
    assert impl.has_control_line("x\nNEXT: Bohr") is True
    assert impl.has_control_line("x\nSTOP: done") is True
    assert impl.has_control_line("I'll push when the gate finishes.") is False


def test_production_wiring_leaves_repair_off() -> None:
    import inspect

    from spirrow_mindwire import loop_runner

    assert "control_line_repair" not in inspect.getsource(loop_runner)
