"""The R-stop row written from ``Conductor._stop`` (T-secretary-guard-carveout PR-4b).

Bohr msg-13483 §2-3 / msg-13522 §1-2 / msg-13621 §1 (c), Einstein round 21 Obj-21-1: the head
fetched this round is the origin when it is the stop's ``last_msg_id`` (case 1) or when
``last_msg_id`` is a post the conductor made in this round, recorded as ``stop_msg_id`` (case 2);
otherwise ``origin_sha256`` is ``None`` with ``origin_unavailable`` (case 3). The saved head, the
round's post ids and the G3 prefetch flag are cleared at every round start; ``s2_applied`` /
``common_exclusion_hit`` / ``inspected`` are ``None``; G3 is matched on the origin; a failing stop
ledger never changes the stop.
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
    conductor, turn_sink = _wired(mcp, disp, sink)
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.HUMAN
    (row,) = sink.lines
    assert row["kind"] == "stop" and row["stop_reason"] == "human"
    assert row["origin_msg_id"] == outcome.last_msg_id
    assert outcome.last_msg_id is not None
    assert row["origin_sha256"] == _sha(_content_of(mcp, outcome.last_msg_id))
    assert row["origin_missing_reason"] is None
    # v2 (msg-13890): S2 is absent in this producer; the re-read fills the observation.
    assert row["s2_applied"] is False and row["common_exclusion_hit"] is False
    assert row["observation_missing_reason"] is None
    # The fake read carries no ``msg_count``, so the response is not shown whole.
    assert row["inspected"]["whole_thread"] is False
    assert row["stop_msg_id"] is None
    assert row["project"] == _thread_ref().project_id
    assert row["thread"] == _thread_ref().thread_id
    # The boundary is taken after the turn's launch rows: it is the last seq assigned.
    kinds = [r["kind"] for r in turn_sink.lines]
    assert "launch_attempt" in kinds and len(kinds) >= 2
    assert row["max_seq"] == max(r["seq"] for r in turn_sink.lines)
    assert row["g3"]["state"] == "not_evaluated"


def test_stop_on_unsaved_head_is_origin_unavailable() -> None:
    mcp = _FakeChatroomMcp()
    sink = _Sink()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), sink)
    conductor._stop(0, StopReason.EMPTY, None, 0, 0)
    conductor._flush_stop_row_unread()  # PR-5a: the row waits for finalize
    conductor._stop_origin = ("m1", "x")
    conductor._stop(0, StopReason.EMPTY, "m2", 0, 0)
    conductor._flush_stop_row_unread()  # PR-5a: the row waits for finalize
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
    # The NEW_NOTICE m4 (develop #748) is this round's post: case 2, the origin stays m3.
    assert outcome.last_msg_id == "m4"
    assert (Role.IMPLEMENTER, "m3") in disp.dispatches  # round 0 did prefetch and route m3
    assert conductor._g3_on_path_head == "m3"  # round 0's G3 state is still held ...
    (row,) = sink.lines
    assert row["origin_msg_id"] == "m3"
    assert row["origin_sha256"] == _sha(_content_of(mcp, "m3"))
    assert row["stop_msg_id"] == "m4"
    # ... but the stop row reads none of it.
    assert row["g3"]["state"] == "not_evaluated"
    assert row["g3"].get("close_reason") is None


@pytest.mark.anyio
async def test_pr_gate_relay_is_the_stop_post_and_writes_no_launch_row() -> None:
    # Obj-18-3 (posting half): the PR gate is not a role turn, so it writes no launch_attempt. The
    # relay it posted in this round is the stop post; the head the round fetched is the origin.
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


def test_begin_round_clears_round_local_provenance() -> None:
    # The production round start (called first in every round of ``_run_rounds``) drops the saved
    # head, this round's post ids and the G3 prefetch flag (gate round 1 Obj-1 / Obj-3).
    mcp = _FakeChatroomMcp()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), _Sink())
    conductor._stop_origin = ("m1", "x")
    conductor._note_round_post("m2")
    conductor._g3_prefetched_this_round = True
    conductor._begin_round()
    assert conductor._stop_origin is None
    assert conductor._round_posts == set()
    assert conductor._g3_prefetched_this_round is False


@pytest.mark.anyio
async def test_round_start_drops_the_previous_rounds_head() -> None:
    # Gate round 1 Obj-1: round 0 fetches m1 and routes it; round 1 stops on HOLD before fetching,
    # carrying m1. The row must not reuse round 0's saved head (case 3, not case 1).
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: [""]})
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    reads = 0

    async def control() -> ControlState:
        nonlocal reads
        reads += 1
        return ControlState.SUPERVISED if reads == 1 else ControlState.HOLD

    conductor._read_control = control  # type: ignore[method-assign]
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.HOLD
    assert outcome.last_msg_id == "m1"
    (row,) = sink.lines
    assert row["origin_msg_id"] == "m1"
    assert row["origin_sha256"] is None
    assert row["origin_missing_reason"] == ORIGIN_UNAVAILABLE


def test_g3_on_origin_survives_a_distinct_stop_post() -> None:
    # Gate round 1 Obj-4 / Obj-23-1: an evaluated current-round G3 result for origin m1 is kept
    # when the stop post m2 differs; matching on m2 would give not_evaluated.
    mcp = _FakeChatroomMcp()
    sink = _Sink()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), sink)
    conductor._begin_round()
    conductor._g3_prefetched_this_round = True
    conductor._g3_on_path_head = "m1"
    conductor._proceed_veto = ("m1", True, 0.9)
    conductor._g3_close_reason = "veto:0.90"
    conductor._g3_close_head = "m1"
    conductor._g3_matched_rule = ("m1", "rule_3")
    conductor._stop_origin = ("m1", "x")
    conductor._note_round_post("m2")
    conductor._stop(0, StopReason.EMPTY, "m2", 0, 0)
    conductor._flush_stop_row_unread()  # PR-5a: the row waits for finalize
    (row,) = sink.lines
    assert (row["origin_msg_id"], row["stop_msg_id"]) == ("m1", "m2")
    assert row["g3"]["state"] == "evaluated"
    assert row["g3"]["head_msg_id"] == "m1"
    assert row["g3"]["vetoed"] is True
    assert row["g3"]["close_reason"] == "veto:0.90"
    assert row["g3"]["matched_rule"] == "rule_3"  # PR-5a: tied to origin m1, not stop post m2


@pytest.mark.anyio
async def test_unencodable_head_is_origin_unavailable() -> None:
    # Gate round 1 Obj-2: a head with an unpaired surrogate cannot be UTF-8 hashed; the run is
    # unchanged and the row says origin_unavailable.
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design \ud800\n\nNEXT: Einstein")
    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["ok\n\nNEXT: human"]})
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.HUMAN
    conductor._stop_origin = ("m1", "design \ud800")
    conductor._stop(0, StopReason.EMPTY, "m1", 0, 0)
    conductor._flush_stop_row_unread()  # PR-5a: the row waits for finalize
    last = sink.lines[-1]
    assert last["origin_msg_id"] == "m1"
    assert last["origin_sha256"] is None
    assert last["origin_missing_reason"] == ORIGIN_UNAVAILABLE


def test_post_of_an_earlier_round_is_not_a_stop_post() -> None:
    # Obj-23-2: only posts of the current round count. The production round start drops a post id
    # noted in an earlier round, so a stop on it is origin_unavailable, not case 2.
    mcp = _FakeChatroomMcp()
    sink = _Sink()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), sink)
    conductor._stop_origin = ("m1", "x")
    conductor._note_round_post("m2")
    conductor._stop(0, StopReason.EMPTY, "m2", 0, 0)
    conductor._flush_stop_row_unread()  # PR-5a: the row waits for finalize
    conductor._begin_round()
    conductor._stop_origin = ("m3", "y")
    conductor._note_round_post("m3")
    conductor._stop(1, StopReason.EMPTY, "m2", 0, 0)
    conductor._flush_stop_row_unread()  # PR-5a: the row waits for finalize
    first, second = sink.lines
    assert (first["origin_msg_id"], first["stop_msg_id"]) == ("m1", "m2")
    assert first["origin_sha256"] == _sha("x")
    assert (second["origin_msg_id"], second["stop_msg_id"]) == ("m2", None)
    assert second["origin_sha256"] is None
    assert second["origin_missing_reason"] == ORIGIN_UNAVAILABLE


# --- PR-5a: the row is written once, after one re-read (msg-13890 §1, Obj-28-4) -------------


class _CountingMcp(_FakeChatroomMcp):
    """Counts thread reads and, when ``meta``, answers with ``msg_count`` / ``last_msg_id``."""

    def __init__(self, *, meta: bool = True) -> None:
        super().__init__()
        self.reads = 0
        self.meta = meta

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        result = await super().call_tool(name, arguments)
        if name == "chatroom_get_thread":
            self.reads += 1
            if self.meta and isinstance(result, dict):
                msgs = result.get("messages", [])
                result["thread"] = {
                    "msg_count": len(msgs),
                    "last_msg_id": msgs[-1]["msg_id"] if msgs else None,
                }
        return result


def _seeded(meta: bool = True) -> tuple[_CountingMcp, _ScriptedDispatcher]:
    mcp = _CountingMcp(meta=meta)
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["ok\n\nNEXT: human"]})
    return mcp, disp


@pytest.mark.anyio
async def test_stop_row_written_once_after_reread() -> None:
    mcp, disp = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    await conductor.run()
    (row,) = sink.lines
    assert row["stop_row_v"] == 3
    assert row["inspected"]["whole_thread"] is True
    assert row["observation_missing_reason"] is None
    assert row["common_exclusion_hit"] is False
    assert conductor._pending_stop_row is None
    await conductor._finalize_stop_row()  # no draft: nothing is read or written
    assert len(sink.lines) == 1


@pytest.mark.anyio
async def test_reread_observation_gets_the_conductors_roster(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # R-stop v3 (msg-14413 §1): the stop-time roster passed to the observation is the
    # conductor's own roster, so ``roster_role`` is the role at the stop, not at evaluation.
    from spirrow_mindwire.secretary_shadow import stop_ledger

    seen: list[Any] = []
    real = stop_ledger.stop_observation

    def spy(*args: Any, **kwargs: Any) -> dict[str, Any]:
        seen.append(kwargs.get("roster"))
        return real(*args, **kwargs)

    monkeypatch.setattr(stop_ledger, "stop_observation", spy)
    mcp, disp = _seeded()
    conductor, _ = _wired(mcp, disp, _Sink())
    await conductor.run()
    assert seen == [conductor._roster]
    assert dict(seen[0]) == dict(_ROSTER)


@pytest.mark.anyio
async def test_no_ledger_means_no_reread() -> None:
    wired_mcp, wired_disp = _seeded()
    conductor, _ = _wired(wired_mcp, wired_disp, _Sink())
    await conductor.run()
    bare_mcp, bare_disp = _seeded()
    bare = Conductor(
        mcp=bare_mcp,
        dispatcher=bare_disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
    )
    await bare.run()
    assert wired_mcp.reads == bare_mcp.reads + 1


@pytest.mark.anyio
async def test_reread_failure_writes_stop_read_failed() -> None:
    mcp, disp = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)

    async def boom() -> Any:
        raise RuntimeError("read refused")

    conductor._read_thread_for_stop = boom  # type: ignore[method-assign]
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.HUMAN
    (row,) = sink.lines
    assert row["observation_missing_reason"] == "stop_read_failed"
    assert row["inspected"] is None and row["common_exclusion_hit"] is None


@pytest.mark.anyio
async def test_observation_exception_is_contained(monkeypatch: pytest.MonkeyPatch) -> None:
    from spirrow_mindwire.secretary_shadow import stop_ledger

    def boom(*_a: Any, **_k: Any) -> Any:
        raise ValueError("bad input")

    monkeypatch.setattr(stop_ledger, "stop_observation", boom)
    mcp, disp = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.HUMAN
    (row,) = sink.lines
    assert row["observation_missing_reason"] == "observation_failed"


@pytest.mark.anyio
async def test_stop_without_origin_keeps_origin_unavailable_and_unknown_boundary() -> None:
    mcp, _ = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), sink)
    conductor._stop(0, StopReason.HOLD, None, 0, 0)
    await conductor._finalize_stop_row()
    (row,) = sink.lines
    assert row["origin_missing_reason"] == ORIGIN_UNAVAILABLE
    assert row["inspected"]["count"] == 1  # the read itself is recorded (Obj-28-3)
    assert row["observation_missing_reason"] == "boundary_unknown"
    assert row["common_exclusion_hit"] is None


@pytest.mark.anyio
async def test_proceed_veto_detail_matches_wrapper() -> None:
    from spirrow_mindwire.decider.hook import run_proceed_veto, run_proceed_veto_detail

    kw: dict[str, Any] = {"thread_id": "T", "round_index": 0, "roster": {}, "messages": []}
    detail = await run_proceed_veto_detail(None, **kw)
    assert (await run_proceed_veto(None, **kw)) == detail[:2]
    assert detail == (False, None, None)


@pytest.mark.anyio
async def test_cancel_during_reread_writes_row_and_reraises() -> None:
    import asyncio

    mcp, _ = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), sink)
    conductor._stop_origin = ("m1", "design\n\nNEXT: Einstein")
    conductor._stop(0, StopReason.EMPTY, "m1", 0, 0)

    reader_cancelled = asyncio.Event()

    async def blocking() -> Any:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            reader_cancelled.set()
            raise

    conductor._read_thread_for_stop = blocking  # type: ignore[method-assign]
    parent = asyncio.ensure_future(conductor._finalize_stop_row())
    await asyncio.sleep(0.01)
    parent.cancel()
    with pytest.raises(asyncio.CancelledError):
        await parent
    (row,) = sink.lines
    assert row["observation_missing_reason"] == "stop_read_failed"
    assert conductor._pending_stop_row is None
    await asyncio.wait_for(reader_cancelled.wait(), timeout=1.0)  # the cancel reached the read
    await asyncio.sleep(0)
    assert not conductor._stop_reread_tasks
    assert len(sink.lines) == 1


@pytest.mark.anyio
async def test_reader_cancelling_itself_is_a_failed_read_not_a_cancel_of_run() -> None:
    """A read task that ends cancelled on its own (not cancelled by the caller or the deadline)
    is recorded as ``stop_read_failed`` and does not abort ``run()`` (PR #758 gate round 2
    Obj 1: pins the ``task.cancelled()`` branch of ``_bounded_stop_reread``)."""
    import asyncio

    mcp, disp = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)

    async def cancels_itself() -> Any:
        raise asyncio.CancelledError

    conductor._read_thread_for_stop = cancels_itself  # type: ignore[method-assign]
    outcome = await asyncio.wait_for(conductor.run(), timeout=5.0)
    assert outcome.stop_reason is StopReason.HUMAN
    (row,) = sink.lines
    assert row["observation_missing_reason"] == "stop_read_failed"
    assert row["inspected"] is None
    await asyncio.sleep(0)
    assert not conductor._stop_reread_tasks
    assert len(sink.lines) == 1


def _slow_cancel_reader(
    *, cleanup_s: float, answer_after_cancel: bool
) -> tuple[Any, dict[str, bool]]:
    import asyncio

    state = {"ended": False}

    async def reader() -> Any:
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await asyncio.sleep(cleanup_s)  # slow to release after the cancel
            state["ended"] = True
            if answer_after_cancel:
                return [], 0, None  # suppresses the cancel and "succeeds" after the deadline
            raise
        return [], 0, None

    return reader, state


@pytest.mark.anyio
@pytest.mark.parametrize("answer_after_cancel", [False, True])
async def test_reread_timeout_bounds_a_slow_to_cancel_reader(
    monkeypatch: pytest.MonkeyPatch, answer_after_cancel: bool
) -> None:
    import asyncio

    from spirrow_mindwire.conductor import core

    monkeypatch.setattr(core, "STOP_REREAD_TIMEOUT_S", 0.05)
    mcp, disp = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    reader, state = _slow_cancel_reader(cleanup_s=0.5, answer_after_cancel=answer_after_cancel)
    conductor._read_thread_for_stop = reader  # type: ignore[method-assign]
    # The outer timeout only catches a hang; the ordering that proves the bounded wait is
    # ``not state["ended"]`` below: run() returned before the reader's cancel cleanup finished
    # (PR #758 gate round 2 advisory 2: no wall-clock bound on the whole run).
    outcome = await asyncio.wait_for(conductor.run(), timeout=5.0)
    assert outcome.stop_reason is StopReason.HUMAN
    (row,) = sink.lines
    assert row["observation_missing_reason"] == "stop_read_failed"
    assert row["inspected"] is None
    assert not state["ended"]
    await asyncio.sleep(0.7)
    assert state["ended"] and not conductor._stop_reread_tasks
    assert len(sink.lines) == 1


@pytest.mark.anyio
async def test_reread_result_after_deadline_is_not_used(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    from spirrow_mindwire.conductor import core

    monkeypatch.setattr(core, "STOP_REREAD_TIMEOUT_S", 0.05)
    mcp, _ = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, _ScriptedDispatcher(mcp, {}), sink)
    conductor._stop_origin = ("m1", "design\n\nNEXT: Einstein")
    conductor._stop(0, StopReason.EMPTY, "m1", 0, 0)
    reader, state = _slow_cancel_reader(cleanup_s=0.05, answer_after_cancel=True)
    conductor._read_thread_for_stop = reader  # type: ignore[method-assign]
    await conductor._finalize_stop_row()
    await asyncio.sleep(0.2)
    assert state["ended"]
    (row,) = sink.lines
    assert row["observation_missing_reason"] == "stop_read_failed"
    assert row["inspected"] is None


class _ShapedMcp(_CountingMcp):
    """Answers the post-stop re-read with a fixed response shape (PR #758 gate round 1 Obj 2)."""

    def __init__(self, response: Any) -> None:
        super().__init__()
        self.response = response
        self.stopped = False

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "chatroom_get_thread" and self.stopped:
            self.reads += 1
            return self.response
        return await super().call_tool(name, arguments)


_MALFORMED: list[Any] = [
    None,
    {},
    {"messages": "invalid"},
    {"messages": ["not-a-dict"]},
    {"messages": [{"msg_id": "m1"}]},
    {"messages": [{"msg_id": "m1", "content": 7}]},
    {"messages": [{"content": "body"}]},
]


async def _run_with_reread(response: Any) -> tuple[_ShapedMcp, dict[str, Any]]:
    mcp = _ShapedMcp(response)
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["ok\n\nNEXT: human"]})
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    real_finalize = conductor._finalize_stop_row

    async def finalize() -> None:
        mcp.stopped = True
        await real_finalize()

    conductor._finalize_stop_row = finalize  # type: ignore[method-assign]
    outcome = await conductor.run()
    assert outcome.stop_reason is StopReason.HUMAN
    (row,) = sink.lines
    return mcp, row


@pytest.mark.anyio
@pytest.mark.parametrize("response", _MALFORMED)
async def test_malformed_reread_response_is_stop_read_failed(response: Any) -> None:
    mcp, row = await _run_with_reread(response)
    assert mcp.reads >= 1
    assert row["observation_missing_reason"] == "stop_read_failed"
    assert row["inspected"] is None and row["common_exclusion_hit"] is None


@pytest.mark.anyio
async def test_empty_reread_list_is_a_good_read() -> None:
    _, row = await _run_with_reread({"messages": []})
    assert row["observation_missing_reason"] != "stop_read_failed"
    assert row["inspected"] is not None and row["inspected"]["count"] == 0


@pytest.mark.anyio
async def test_unread_flush_uses_the_ledger_constant() -> None:
    from spirrow_mindwire.secretary_shadow.stop_ledger import STOP_READ_FAILED

    mcp, disp = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)
    conductor._pending_stop_row = {"stop_row_v": 2}
    conductor._flush_stop_row_unread()
    (row,) = sink.lines
    assert row["observation_missing_reason"] == STOP_READ_FAILED


@pytest.mark.anyio
async def test_board_end_failure_still_writes_the_stop_row() -> None:
    # PR #758 gate round 1 Obj 1: when the board end raises on the outcome path, the re-read is
    # skipped but the waiting row is still written once, as stop_read_failed, and the error
    # propagates.
    mcp, disp = _seeded()
    sink = _Sink()
    conductor, _ = _wired(mcp, disp, sink)

    async def boom(sessions: Any, **kw: Any) -> None:
        raise RuntimeError("board end failed")

    conductor._end_board_sessions = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError, match="board end failed"):
        await conductor.run()
    (row,) = sink.lines
    assert row["observation_missing_reason"] == "stop_read_failed"
    assert row["inspected"] is None
    assert conductor._pending_stop_row is None
    await conductor._finalize_stop_row()
    assert len(sink.lines) == 1
