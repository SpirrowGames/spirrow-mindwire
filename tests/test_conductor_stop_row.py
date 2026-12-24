"""The R-stop row written from ``Conductor._stop`` (T-secretary-guard-carveout PR-4b).

Bohr msg-13483 §2-3 / msg-13522 §1-2, Einstein round 21 Obj-21-1: the head fetched each round is
saved once and used for ``origin_sha256`` only when it is the stop's ``last_msg_id`` (else
``None`` with ``origin_unavailable``); ``s2_applied`` / ``common_exclusion_hit`` / ``inspected``
are ``None``; a stop before this round's prefetch never reads an earlier round's G3 state; a
failing stop ledger never changes the stop.
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

import pytest
from test_conductor_core import (
    _ROSTER,
    _attested,
    _FakeChatroomMcp,
    _ScriptedDispatcher,
    _thread_ref,
)

from spirrow_mindwire.conductor.control import ControlState
from spirrow_mindwire.conductor.core import Conductor, StopReason
from spirrow_mindwire.secretary_shadow.stop_ledger import ORIGIN_UNAVAILABLE, StopLedger
from spirrow_mindwire.secretary_shadow.turn_ledger import TurnLedger
from spirrow_mindwire.value_objects import Role


class _Sink:
    def __init__(self, *, broken: bool = False) -> None:
        self.broken = broken
        self.lines: list[dict[str, Any]] = []

    def __call__(self, line: str) -> None:
        if self.broken:
            raise OSError("disk full")
        self.lines.append(json.loads(line))


def _wired(
    mcp: _FakeChatroomMcp, disp: _ScriptedDispatcher, stop_sink: _Sink
) -> tuple[Conductor, _Sink]:
    turn_sink = _Sink()
    turn = TurnLedger(writer=turn_sink)
    conductor = Conductor(
        mcp=mcp,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        turn_ledger=turn,
        stop_ledger=StopLedger(turn, writer=stop_sink),
    )
    return conductor, turn_sink


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _content_of(mcp: _FakeChatroomMcp, msg_id: str) -> str:
    (msg,) = [m for m in mcp._messages if m["msg_id"] == msg_id]
    return str(msg["content"])


@pytest.mark.anyio
async def test_stop_writes_row_with_origin_hash() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["ok\n\nNEXT: human"]})
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.HUMAN
    (row,) = sink.lines
    assert row["kind"] == "stop" and row["stop_reason"] == "human"
    assert row["origin_msg_id"] == outcome.last_msg_id
    assert outcome.last_msg_id is not None
    assert row["origin_sha256"] == _sha(_content_of(mcp, outcome.last_msg_id))
    assert row["origin_missing_reason"] is None
    assert row["s2_applied"] is None and row["common_exclusion_hit"] is None
    assert row["inspected"] is None
    assert row["stop_msg_id"] is None
    assert row["project"] == _thread_ref().project_id
    assert row["thread"] == _thread_ref().thread_id
    # One launch_attempt + one launch_result were assigned before the stop.
    assert row["max_seq"] >= 0
    assert row["g3"]["state"] == "not_evaluated"


def test_stop_on_unsaved_head_is_origin_unavailable() -> None:
    mcp = _FakeChatroomMcp()
    sink = _Sink()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), sink)
    conductor._stop(0, StopReason.EMPTY, None, 0, 0)
    conductor._stop_origin = ("m1", _sha("x"))
    conductor._stop(0, StopReason.EMPTY, "m2", 0, 0)
    for row in sink.lines:
        assert row["origin_sha256"] is None
        assert row["origin_missing_reason"] == ORIGIN_UNAVAILABLE
    assert [r["origin_msg_id"] for r in sink.lines] == [None, "m2"]


@pytest.mark.anyio
async def test_failing_stop_ledger_does_not_change_the_stop() -> None:
    def run_once(sink: _Sink) -> Any:
        mcp = _FakeChatroomMcp()
        mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
        disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["ok\n\nNEXT: human"]})
        conductor, turn_sink = _wired(mcp, disp, sink)
        return conductor, turn_sink, mcp

    ok_conductor, _, ok_mcp = run_once(_Sink())
    ok = await ok_conductor.run()
    broken_conductor, turn_sink, broken_mcp = run_once(_Sink(broken=True))
    broken = await broken_conductor.run()
    assert (broken.stop_reason, broken.last_msg_id, broken.rounds) == (
        ok.stop_reason,
        ok.last_msg_id,
        ok.rounds,
    )
    assert len(broken_mcp.posts) == len(ok_mcp.posts)
    gaps = [r for r in turn_sink.lines if r.get("kind") == "gap"]
    assert len(gaps) == 1 and gaps[0]["lost_seq_ranges"] == []


@pytest.mark.anyio
async def test_stop_before_prefetch_on_the_same_head_reads_no_earlier_g3_state() -> None:
    # Obj-21-1: round 0 prefetches the naysayer proceed m3 (G3 on path, evaluated) and routes it;
    # the implementer posts nothing, so round 1 stops on NO_PROGRESS against the same head m3
    # before any prefetch. The row must not carry round 0's G3 result or close reason.
    mcp = _FakeChatroomMcp()
    mcp.seed(author="human", content="kickoff\n\nNEXT: Bohr")
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    mcp.seed(
        author="Einstein",
        content=_attested("sound, build it\n\nTIER-C-CHECK: none\nNEXT: Heisenberg"),
    )
    disp = _ScriptedDispatcher(mcp, {})
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    conductor._control_state = ControlState.RUN
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.NO_PROGRESS
    assert outcome.last_msg_id == "m3"
    assert (Role.IMPLEMENTER, "m3") in disp.dispatches  # round 0 did prefetch and route m3
    assert conductor._g3_on_path_head == "m3"  # round 0's G3 state is still held ...
    (row,) = sink.lines
    assert row["origin_msg_id"] == "m3"
    assert row["origin_sha256"] == _sha(_content_of(mcp, "m3"))
    # ... but the stop row reads none of it.
    assert row["g3"]["state"] == "not_evaluated"
    assert row["g3"].get("close_reason") is None


@pytest.mark.anyio
async def test_pr_gate_post_is_the_stop_origin_and_writes_no_launch_row() -> None:
    # Obj-18-3 (posting half): the PR gate is not a role turn, so it writes no launch_attempt, but
    # the relay it posted is a thread post like any other and is the stop's origin.
    from test_conductor_core import _ScriptedPrGate

    from spirrow_mindwire.github.client import ReviewEvent

    mcp = _FakeChatroomMcp()
    mcp.seed(author="Heisenberg", content="opened the PR\n\nNEXT: pr-review acme/widgets#7")
    disp = _ScriptedDispatcher(mcp, {})
    turn_sink = _Sink()
    turn = TurnLedger(writer=turn_sink)
    sink = _Sink()
    conductor = Conductor(
        mcp=mcp,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        orchestrator=_ScriptedPrGate(mcp, ReviewEvent.COMMENT),
        turn_ledger=turn,
        stop_ledger=StopLedger(turn, writer=sink),
    )
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.HUMAN
    assert [r for r in turn_sink.lines if r.get("kind") == "launch_attempt"] == []
    (row,) = sink.lines
    # msg-13621 §1 (c), case 2: the stop's last msg is the gate's relay m2, posted in this round;
    # the origin is the head m1 the round fetched, and m2 is recorded as the stop post.
    assert outcome.last_msg_id == "m2"
    assert row["origin_msg_id"] == "m1"
    assert row["origin_sha256"] == _sha(_content_of(mcp, "m1"))
    assert row["origin_missing_reason"] is None
    assert row["stop_msg_id"] == "m2"


def test_post_of_an_earlier_round_is_not_a_stop_post() -> None:
    # Obj-23-2: only posts of the current round count. A post id noted in an earlier round is
    # cleared at the round start, so a stop on it is origin_unavailable, not case 2.
    mcp = _FakeChatroomMcp()
    sink = _Sink()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), sink)
    conductor._stop_origin = ("m1", _sha("x"))
    conductor._note_round_post("m2")
    conductor._stop(0, StopReason.EMPTY, "m2", 0, 0)
    conductor._round_posts = set()  # what the next round's start does
    conductor._note_round_post("m3")
    conductor._stop(1, StopReason.EMPTY, "m2", 0, 0)
    first, second = sink.lines
    assert (first["origin_msg_id"], first["stop_msg_id"]) == ("m1", "m2")
    assert first["origin_sha256"] == _sha("x")
    assert (second["origin_msg_id"], second["stop_msg_id"]) == ("m2", None)
    assert second["origin_sha256"] is None
    assert second["origin_missing_reason"] == ORIGIN_UNAVAILABLE
