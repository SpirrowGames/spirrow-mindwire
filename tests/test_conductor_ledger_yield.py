"""The stage S save-before-launch check in the conductor (T-secretary-guard-carveout).

Bohr msg-13432 §1-2 / msg-13435 §1-2, Einstein msg-13436 Obj-18-1 / Obj-18-2: a role turn is
dispatched only after its ``launch_attempt`` row was saved; budget first, ledger second; a failed
save stops the run on ``ledger_yield`` with nothing dispatched or posted and the head unchanged;
the sweep's same-head launch count (reason-agnostic) stands a head that keeps yielding down.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from test_conductor_core import _ROSTER, _FakeChatroomMcp, _ScriptedDispatcher, _thread_ref
from test_run_budget_yield import _Clock, _phase, clock  # noqa: F401 — fixture

from spirrow_mindwire.conductor.core import Conductor, StopReason
from spirrow_mindwire.conductor.head_skip import TERMINAL_STOP_REASONS
from spirrow_mindwire.conductor.run_budget import NON_IMPLEMENTER_RESERVE_S
from spirrow_mindwire.conductor.stall import STALL_THRESHOLD
from spirrow_mindwire.conductor.stop_detail import (
    DETAILS_BY_REASON,
    NOTICE_POLICY,
    NoticePolicy,
    StopDetail,
)
from spirrow_mindwire.conductor.stop_kind import STOP_KIND_BY_STOP_REASON
from spirrow_mindwire.secretary_shadow.turn_ledger import TurnLedger
from spirrow_mindwire.value_objects import Role


class _Sink:
    """A ledger writer that fails while ``broken`` and keeps the lines it accepted."""

    def __init__(self) -> None:
        self.broken = False
        self.lines: list[dict[str, Any]] = []

    def __call__(self, line: str) -> None:
        if self.broken:
            raise OSError("disk full")
        self.lines.append(json.loads(line))

    def attempts(self) -> list[dict[str, Any]]:
        return [r for r in self.lines if r.get("kind") == "launch_attempt"]


def _conductor(mcp: Any, disp: Any, ledger: TurnLedger | None, **kw: Any) -> Conductor:
    return Conductor(
        mcp=mcp,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        turn_ledger=ledger,
        **kw,
    )


def _seeded() -> tuple[_FakeChatroomMcp, _ScriptedDispatcher]:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["ok\n\nNEXT: human"]})
    return mcp, disp


@pytest.mark.anyio
async def test_unsaved_launch_attempt_dispatches_nothing() -> None:
    sink = _Sink()
    sink.broken = True
    mcp, disp = _seeded()
    outcome = await _conductor(mcp, disp, TurnLedger(writer=sink)).run()
    assert outcome.stop_reason is StopReason.LEDGER_YIELD
    assert outcome.last_msg_id == "m1"  # the head that asked for the turn
    assert disp.dispatches == []
    assert mcp.posts == []


@pytest.mark.anyio
async def test_saved_launch_attempt_dispatches_the_role_turn() -> None:
    sink = _Sink()
    mcp, disp = _seeded()
    outcome = await _conductor(mcp, disp, TurnLedger(writer=sink)).run()
    assert outcome.stop_reason is not StopReason.LEDGER_YIELD
    assert len(disp.dispatches) == 1
    (row,) = sink.attempts()
    assert row["role"] == Role.NAYSAYER.value
    assert row["thread"] == _thread_ref().thread_id
    assert row["launch_gate_v"] == 1


@pytest.mark.anyio
async def test_recovered_ledger_runs_the_same_head_next_tick() -> None:
    sink = _Sink()
    sink.broken = True
    mcp, disp = _seeded()
    first = await _conductor(mcp, disp, TurnLedger(writer=sink)).run()
    assert first.stop_reason is StopReason.LEDGER_YIELD
    sink.broken = False  # recovered before the stall threshold
    second = await _conductor(
        mcp, disp, TurnLedger(writer=sink), launches_same_head=2, launch_head_msg_id="m1"
    ).run()
    assert second.stop_reason is not StopReason.LEDGER_YIELD
    assert len(disp.dispatches) == 1
    assert len(sink.attempts()) == 1


@pytest.mark.anyio
async def test_a_head_that_keeps_yielding_is_stood_down_at_the_threshold() -> None:
    """The sweep's count is per head, whatever the earlier stops were; at the threshold the
    watchdog stands it down before any ledger write is tried."""
    sink = _Sink()
    sink.broken = True
    mcp, disp = _seeded()
    outcome = await _conductor(
        mcp,
        disp,
        TurnLedger(writer=sink),
        launches_same_head=STALL_THRESHOLD,
        launch_head_msg_id="m1",
    ).run()
    assert outcome.stop_reason is StopReason.STALLED
    assert disp.dispatches == []


@pytest.mark.anyio
async def test_budget_yield_writes_no_launch_attempt(clock: _Clock) -> None:  # noqa: F811
    sink = _Sink()
    mcp, disp = _seeded()
    outcome = await _conductor(
        mcp, disp, TurnLedger(writer=sink), run_phase=_phase(clock, NON_IMPLEMENTER_RESERVE_S - 1)
    ).run()
    assert outcome.stop_reason is StopReason.BUDGET_YIELD
    assert sink.attempts() == []
    assert disp.dispatches == []


@pytest.mark.anyio
async def test_no_ledger_wired_dispatches_as_before() -> None:
    mcp, disp = _seeded()
    outcome = await _conductor(mcp, disp, None).run()
    assert outcome.stop_reason is not StopReason.LEDGER_YIELD
    assert len(disp.dispatches) == 1


def test_ledger_yield_is_its_own_non_terminal_retry_stop() -> None:
    assert StopReason.LEDGER_YIELD.value == "ledger_yield"
    assert StopReason.LEDGER_YIELD.value not in TERMINAL_STOP_REASONS
    assert STOP_KIND_BY_STOP_REASON[StopReason.LEDGER_YIELD] is None
    assert DETAILS_BY_REASON[StopReason.LEDGER_YIELD] == frozenset({StopDetail.LEDGER_YIELD})
    assert NOTICE_POLICY[StopDetail.LEDGER_YIELD] is NoticePolicy.RETRY_EVENT_ONLY
    assert StopDetail.LEDGER_YIELD not in DETAILS_BY_REASON[StopReason.BUDGET_YIELD]
