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

import asyncio
import logging
import sys
import time
import types
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, NoReturn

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
from spirrow_mindwire.adapters._stall_observer import (
    StallObserver,
    job_activity_fields,
    job_activity_from_info,
    spawn_env_has_api_key,
)
from spirrow_mindwire.adapters.claude_code_sdk import SdkTurnTimeoutError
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
        job_module=_FakeJobModule(),
        **{"turn_timeout_seconds": 5.0, **kw},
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


# --------------------------------------------------------------------------- #
# PR #713 round 1
# --------------------------------------------------------------------------- #


def test_observation_frozen_after_close(caplog: pytest.LogCaptureFixture) -> None:
    """Obj-1-3: what streams during cancellation grace is not measured."""
    obs, clock = _observer()
    _feed(obs, clock, [(5.0, _text("working"))])
    clock.now = 600.0
    obs.close(completed=False)
    _feed(obs, clock, [(608.0, _text("late", "m2"))])
    clock.now = 610.0
    obs.close(completed=False)
    assert obs.max_silence_s == pytest.approx(5.0)
    assert obs.would_stop is False


def test_censored_pending_tool_is_a_wait_not_silence(caplog: pytest.LogCaptureFixture) -> None:
    """Obj-1-5: a tool pending at the cutoff is a censored wait, never censored silence."""
    obs, clock = _observer()
    call = AssistantMessage(content=[_tool("b1", timeout=7_200_000)], model="m", message_id="m1")
    with caplog.at_level(logging.INFO):
        _feed(obs, clock, [(1.0, call)])
        clock.now = 1800.0
        obs.close(completed=False)
    assert "implementer.stall_watch silence_s" not in caplog.text
    assert "tool_use_id=b1" in caplog.text
    assert "declared_timeout_ms=7200000" in caplog.text
    assert "waited_s=1799.0 censored=true" in caplog.text


def test_job_activity_from_pywin32_shape() -> None:
    """Obj-1-8: the dict pywin32 returns for JobObjectBasicAndIoAccountingInformation."""
    info = {
        "BasicInfo": {
            "TotalUserTime": 2_500_000,
            "TotalKernelTime": 700_000,
            "ThisPeriodTotalUserTime": 2_500_000,
            "ThisPeriodTotalKernelTime": 700_000,
            "TotalPageFaultCount": 10,
            "TotalProcesses": 3,
            "ActiveProcesses": 2,
            "TotalTerminatedProcesses": 0,
        },
        "IoInfo": {
            "ReadOperationCount": 4,
            "WriteOperationCount": 5,
            "OtherOperationCount": 6,
            "ReadTransferCount": 100,
            "WriteTransferCount": 200,
            "OtherTransferCount": 300,
        },
    }
    assert job_activity_from_info(info) == {
        "cpu_user_100ns": 2_500_000,
        "cpu_kernel_100ns": 700_000,
        "io_ops": 15,
        "active_processes": 2,
    }
    with pytest.raises(KeyError):
        job_activity_from_info({"BasicInfo": info["BasicInfo"]})


def test_job_activity_unreadable_handle_is_none() -> None:
    assert job_activity_fields(None) is None
    assert job_activity_fields(object()) is None


@pytest.mark.skipif(not sys.platform.startswith("win"), reason="needs win32job")
def test_job_activity_live_job_object() -> None:
    import win32job

    handle = win32job.CreateJobObject(None, "")
    fields = job_activity_fields(handle)
    assert fields is not None
    assert fields["active_processes"] == 0
    assert all(isinstance(v, int) for v in fields.values())


def test_is_control_line_only() -> None:
    assert impl.is_control_line_only("NEXT: Bohr") is True
    assert impl.is_control_line_only("  STOP: done\n") is True
    assert impl.is_control_line_only("NEXT: pr-review SpirrowGames/spirrow-mindwire#713") is True
    # Obj-2-4: companions are not accepted (fix_cut), malformed directives neither.
    assert impl.is_control_line_only("CONTINUE: x\nNEXT: Heisenberg") is False
    assert impl.is_control_line_only("STOP: Here is my rewritten answer\nNEXT: Bohr") is False
    assert impl.is_control_line_only("BLOCKED-ON: pr o/r#1\n\nNEXT: Bohr") is False
    assert impl.is_control_line_only("STOP: Here is my rewritten answer") is False
    assert impl.is_control_line_only("NEXT: human") is False
    assert impl.is_control_line_only("NEXT: none") is False
    assert impl.is_control_line_only("NEXT: Bohr (please review)") is False
    assert impl.is_control_line_only("I need more information") is False
    assert impl.is_control_line_only("rewritten answer\nNEXT: Bohr") is False
    assert impl.is_control_line_only("NEXT: Bohr\nmore prose") is False


@pytest.mark.anyio
async def test_control_line_repair_rejects_prose(tmp_path: Path) -> None:
    """Obj-1-6: a repair answer that is not only control lines leaves the body alone."""
    client = _RecordingClient(
        [[_text("work done"), _final()], [_text("new answer\nNEXT: Bohr", "m9"), _final()]]
    )
    captured = await _run(_adapter(tmp_path, client, control_line_repair=True))
    assert [d.body for d in captured] == ["work done"]


class _RepairHangsClient(_RecordingClient):
    def receive_response(self) -> Any:
        if len(self.prompts) >= 2:
            return self._hang()
        return super().receive_response()

    async def _hang(self) -> Any:
        await asyncio.sleep(60)
        yield None


@pytest.mark.anyio
async def test_control_line_repair_timeout_keeps_original_body(tmp_path: Path) -> None:
    """Obj-1-7: a confirmed repair timeout still delivers the completed reply."""
    client = _RepairHangsClient([[_text("work done"), _final()], []])
    adapter = _adapter(tmp_path, client, control_line_repair=True, turn_timeout_seconds=0.5)
    captured = await _run(adapter)
    assert [d.body for d in captured] == ["work done"]


class _SlowQueryClient(_RecordingClient):
    def __init__(self, turns: list[list[Any]], query_s: float) -> None:
        super().__init__(turns)
        self._query_s = query_s

    async def query(self, prompt: str) -> None:
        await asyncio.sleep(self._query_s)
        await super().query(prompt)


@pytest.mark.anyio
async def test_query_time_counts_against_the_one_deadline(tmp_path: Path) -> None:
    """Obj-1-2: a slow query shortens the drain; a hanging query is bounded too."""
    client = _SlowQueryClient([[_text("x\nNEXT: Bohr"), _final()]], query_s=0.3)
    client._receive_hang = 0.6
    adapter = _adapter(tmp_path, client, turn_timeout_seconds=0.6)
    started = time.monotonic()
    with pytest.raises(impl.ImplementerSdkTurnTimeoutError):
        await _run(adapter)
    assert time.monotonic() - started < 0.85

    hanging = _SlowQueryClient([[_final()]], query_s=60)
    adapter = _adapter(tmp_path, hanging, turn_timeout_seconds=0.3)
    with pytest.raises(impl.ImplementerSdkTurnTimeoutError):
        await _run(adapter)


@pytest.mark.anyio
async def test_cutoff_logs_summary_before_unconfirmed_exit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Obj-1-4: the cut-off turn's observation is out before the exit-7 hook runs."""
    seen_at_hook: list[str] = []

    class _ExitError(Exception):
        pass

    def _hook(_what: str, _state: Any) -> Any:
        seen_at_hook.append(caplog.text)
        raise _ExitError

    monkeypatch.setattr(impl, "_DRAIN_CANCEL_CONFIRM_S", 0.05)
    client = _RecordingClient([[_final()]])
    adapter = _adapter(tmp_path, client, turn_timeout_seconds=0.2, on_shutdown_unconfirmed=_hook)
    gate = asyncio.Event()

    async def _never(_client: Any, **_kw: Any) -> str:
        while not gate.is_set():
            try:
                await gate.wait()
            except asyncio.CancelledError:
                continue
        return "late"

    monkeypatch.setattr(impl, "_drain_reply", _never)
    with caplog.at_level(logging.INFO), pytest.raises(impl.ImplementerSdkDeliveryError):
        await _run(adapter)
    assert seen_at_hook and "implementer.stall_watch_summary completed=false" in seen_at_hook[0]
    gate.set()
    await asyncio.sleep(0)


# --------------------------------------------------------------------------- #
# PR-2: the silence stop (Bohr msg-15834 §1 / msg-15940, Einstein go msg-15941)
# --------------------------------------------------------------------------- #


def test_default_turn_reserve_fits_soft_run_budget() -> None:
    """msg-15834 §1.1: the 63 min ceiling + the yield margin fits the 3,940 s soft budget."""
    from spirrow_mindwire.conductor.run_budget import YIELD_MARGIN_S
    from spirrow_mindwire.config import DEFAULT_CONDUCTOR_RUN_BUDGET_S

    assert impl._DEFAULT_TURN_TIMEOUT_SECONDS == 3780.0
    assert impl._DEFAULT_TURN_TIMEOUT_SECONDS + YIELD_MARGIN_S <= DEFAULT_CONDUCTOR_RUN_BUDGET_S


def test_stall_due_after_silence_with_nothing_pending() -> None:
    obs, clock = _observer()
    _feed(obs, clock, [(10.0, _text("thinking"))])
    clock.now = 10.0 + SILENCE - 1
    assert obs.stall_due() is None
    clock.now = 10.0 + SILENCE
    assert obs.stall_due() == SILENCE
    assert obs.last_event == "block"


def test_last_event_keeps_tool_use() -> None:
    """PR #810 Obj-1-2: a new tool_use block is reported as ``tool_use``, not ``block``."""
    obs, clock = _observer()
    _feed(obs, clock, [(1.0, AssistantMessage(content=[_tool("t1")], model="m", message_id="a"))])
    assert obs.last_event == "tool_use"
    # The last new block decides: text after the tool_use in the same message is a ``block``.
    obs, clock = _observer()
    msg = AssistantMessage(content=[_tool("t1"), TextBlock(text="x")], model="m", message_id="b")
    _feed(obs, clock, [(1.0, msg)])
    assert obs.last_event == "block"


def test_last_event_tool_use_keeps_pre_pending_gap() -> None:
    """The gap before a tool_use is still measured as a no-tool-pending gap."""
    obs, clock = _observer()
    _feed(obs, clock, [(SILENCE + 5, AssistantMessage(content=[_tool("t1")], model="m"))])
    assert obs.max_silence_s == SILENCE + 5
    assert obs.would_stop is True
    assert obs.last_event == "tool_use"


def test_stall_due_never_while_tool_pending() -> None:
    obs, clock = _observer()
    _feed(obs, clock, [(1.0, AssistantMessage(content=[_tool("t1")], model="m", message_id="a"))])
    clock.now = 1.0 + 10 * SILENCE
    assert obs.stall_due() is None


def test_stall_due_not_right_after_long_tool_wait() -> None:
    """Obj-10-1 (a): a tool wait past 600 s that just answered is not a silence."""
    obs, clock = _observer()
    _feed(
        obs,
        clock,
        [
            (1.0, AssistantMessage(content=[_tool("t1")], model="m", message_id="a")),
            (1.0 + 3 * SILENCE, _result_of("t1")),
        ],
    )
    assert obs.stall_due() is None
    assert obs.last_event == "tool_result"
    clock.now = 1.0 + 4 * SILENCE - 1
    assert obs.stall_due() is None
    clock.now = 1.0 + 4 * SILENCE
    assert obs.stall_due() == SILENCE


def test_stall_due_waits_for_every_parallel_tool() -> None:
    """Obj-10-1 (b): one of two parallel tools answering leaves the other pending."""
    obs, clock = _observer()
    _feed(
        obs,
        clock,
        [
            (1.0, AssistantMessage(content=[_tool("t1"), _tool("t2")], model="m", message_id="a")),
            (2.0, _result_of("t1")),
        ],
    )
    clock.now = 2.0 + 5 * SILENCE
    assert obs.stall_due() is None
    _feed(obs, clock, [(2.0 + 5 * SILENCE, _result_of("t2"))])
    clock.now = 2.0 + 6 * SILENCE
    assert obs.stall_due() == SILENCE


def test_stall_due_counts_from_start_without_activity() -> None:
    """Obj-10-1 (d): with no activity at all, the silence runs from :meth:`start` (PR-1)."""
    clock = _Clock()
    obs = StallObserver(silence_s=SILENCE, clock=clock, session="s")
    clock.now = 5 * SILENCE
    assert obs.stall_due() is None  # not started: the query phase is bounded by the ceiling
    clock.now = 100.0
    obs.start()
    clock.now = 100.0 + SILENCE
    assert obs.stall_due() == SILENCE
    assert obs.last_event == "start"


def test_stall_due_not_while_deltas_keep_coming() -> None:
    obs, clock = _observer()
    _feed(obs, clock, [(float(t), _delta()) for t in range(0, 3000, 300)])
    clock.now = 2700.0 + SILENCE - 1
    assert obs.stall_due() is None


def test_stall_due_none_after_close() -> None:
    """Obj-10-1 (c): once the turn ended one way, the watchdog decides nothing more."""
    obs, clock = _observer()
    clock.now = 2 * SILENCE
    obs.close(completed=True)
    assert obs.stall_due() is None


def _never_unconfirmed() -> NoReturn:
    raise AssertionError("cancel should be confirmed")


@pytest.mark.anyio
async def test_watchdog_stops_silent_turn() -> None:
    expired: list[int] = []
    stalls: list[float] = []

    async def _hang() -> str:
        await asyncio.sleep(60)
        return "never"

    def _unconfirmed() -> Any:
        raise AssertionError("cancel should be confirmed")

    started = time.monotonic()
    with pytest.raises(impl.SdkTurnStalledError) as info:
        await impl._run_bounded(
            _hang,
            deadline=time.monotonic() + 30,
            on_unconfirmed=_unconfirmed,
            on_expired=lambda: expired.append(1),
            stall_due=lambda: 601.0,
            poll_s=0.01,
            on_stall=stalls.append,
        )
    assert time.monotonic() - started < 5
    assert info.value.silence_s == 601.0
    assert expired == [1]
    assert stalls == [601.0]


@pytest.mark.anyio
async def test_watchdog_prefers_finished_task() -> None:
    """Obj-10-1 (c): a task that finished is returned, never also stopped."""
    calls: list[int] = []

    async def _quick() -> str:
        return "done"

    def _due() -> float:
        calls.append(1)
        return 601.0

    result = await impl._run_bounded(
        _quick,
        deadline=time.monotonic() + 30,
        on_unconfirmed=_never_unconfirmed,
        stall_due=_due,
        poll_s=0.01,
    )
    assert result == "done"
    assert calls == []


@pytest.mark.anyio
async def test_watchdog_ceiling_wins_over_stall_at_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Obj-10-1 (c) / PR #810 Obj-1-3: with a stall due at the ceiling, the stop is the timeout.

    The adapter's clock is controlled: the task moves it to the deadline, so when the wait wakes
    the deadline has passed whatever the real timer's precision, and a stall is due throughout.
    """
    expired: list[int] = []
    due_calls: list[int] = []
    stalls: list[float] = []
    clock = _Clock()
    monkeypatch.setattr(impl, "time", types.SimpleNamespace(monotonic=clock))

    async def _hang() -> str:
        clock.now = 1.0
        await asyncio.sleep(60)
        return "never"

    def _due() -> float:
        due_calls.append(1)
        return 601.0

    with pytest.raises(SdkTurnTimeoutError) as info:
        await impl._run_bounded(
            _hang,
            deadline=0.05,
            on_unconfirmed=_never_unconfirmed,
            on_expired=lambda: expired.append(1),
            stall_due=_due,
            poll_s=10.0,
            on_stall=stalls.append,
        )
    assert not isinstance(info.value, impl.SdkTurnStalledError)
    assert expired == [1]
    assert due_calls == []
    assert stalls == []


@pytest.mark.anyio
async def test_stall_stop_is_handled_as_turn_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A silent turn ends as ``adapter.turn_timeout`` with a distinct ``stall_stop`` log line."""
    real = StallObserver
    monkeypatch.setattr(impl, "StallObserver", lambda **kw: real(silence_s=0.1, **kw))
    monkeypatch.setattr(impl, "_STALL_POLL_S", 0.02)
    client = _RecordingClient([[_final()]])
    client._receive_hang = 30
    adapter = _adapter(tmp_path, client, turn_timeout_seconds=20.0)
    started = time.monotonic()
    with caplog.at_level(logging.INFO), pytest.raises(impl.ImplementerSdkTurnTimeoutError):
        await _run(adapter)
    assert time.monotonic() - started < 5
    assert caplog.text.count("implementer.stall_stop silence_s=") == 1
    assert "last_event=start" in caplog.text
    assert "implementer.stall_watch_summary completed=false" in caplog.text
    session = next(iter(adapter._sessions.values()))
    assert session.error is not None and session.error.code == "adapter.turn_timeout"


@pytest.mark.anyio
async def test_stall_stop_unconfirmed_cancel_takes_exit_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """A stall stop whose cancel is ignored goes to the same shutdown-unconfirmed hook (exit 7),
    and the ``implementer.stall_stop`` line is written before that hook runs."""
    hooked: list[str] = []
    stall_lines_at_hook: list[bool] = []

    class _ExitError(Exception):
        pass

    def _hook(what: str, _state: Any) -> Any:
        hooked.append(what)
        # PR #810 Obj-1-1: the stall diagnostic is already written when the exit path runs.
        stall_lines_at_hook.append("implementer.stall_stop silence_s=" in caplog.text)
        raise _ExitError

    real = StallObserver
    monkeypatch.setattr(impl, "StallObserver", lambda **kw: real(silence_s=0.1, **kw))
    monkeypatch.setattr(impl, "_STALL_POLL_S", 0.02)
    monkeypatch.setattr(impl, "_DRAIN_CANCEL_CONFIRM_S", 0.05)
    gate = asyncio.Event()

    async def _never(_client: Any, **_kw: Any) -> str:
        while not gate.is_set():
            try:
                await gate.wait()
            except asyncio.CancelledError:
                continue
        return "late"

    monkeypatch.setattr(impl, "_drain_reply", _never)
    adapter = _adapter(
        tmp_path,
        _RecordingClient([[_final()]]),
        turn_timeout_seconds=20.0,
        on_shutdown_unconfirmed=_hook,
    )
    with caplog.at_level(logging.INFO), pytest.raises(impl.ImplementerSdkDeliveryError):
        await _run(adapter)
    assert hooked == ["drain"]
    assert stall_lines_at_hook == [True]
    assert caplog.text.count("implementer.stall_stop silence_s=") == 1
    gate.set()
    await asyncio.sleep(0)
