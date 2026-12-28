"""The run-scoped record of the last role post this run caused (T48 increment A2b-1a).

Bohr msg-14694 rule 5 / msg-14758, Einstein msg-14756 advisory 2: the id is cleared at run start,
overwritten only by a read that finds a role reply after the head a role was dispatched on, kept
across a round with no reply, and never taken from an earlier run. Nothing reads it yet (A2b-2).

| test | how the run ends |
|---|---|
| test_last_role_post_survives_a_round_without_reply | no run (method level) |
| test_dispatch_head_missing_records_nothing | no run (method level) |
| test_last_of_several_replies_wins | no run (method level) |
| test_post_by_another_participant_is_not_taken | no run (method level) |
| test_run_records_the_role_reply | normal end (stops on NEXT: human) |
| test_run_without_role_reply_keeps_none | normal end (no-progress: dispatched role posts nothing) |
| test_next_run_starts_empty | normal end (EMPTY) after a recorded id |
"""

from __future__ import annotations

from typing import Any

import pytest
from test_conductor_core import _ROSTER, _FakeChatroomMcp, _ScriptedDispatcher, _thread_ref

from spirrow_mindwire.conductor.core import Conductor
from spirrow_mindwire.value_objects import Role


def _conductor(mcp: _FakeChatroomMcp, disp: _ScriptedDispatcher) -> Conductor:
    return Conductor(
        mcp=mcp,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
    )


def _m(msg_id: str, author: str) -> dict[str, Any]:
    return {"msg_id": msg_id, "author": author, "content": "x"}


def _arm(c: Conductor, head: str, identity: str) -> None:
    c._role_dispatch_head = head
    c._role_dispatch_identity = identity


def test_last_role_post_survives_a_round_without_reply() -> None:
    mcp = _FakeChatroomMcp()
    c = _conductor(mcp, _ScriptedDispatcher(mcp, {}))
    thread = [_m("h", "Bohr"), _m("msg-A", "Einstein")]
    _arm(c, "h", "Einstein")
    c._note_role_post(thread)
    assert c._last_role_post_id == "msg-A"
    c._begin_round()
    thread.append(_m("msg-B", "Heisenberg"))
    _arm(c, "msg-A", "Heisenberg")
    c._note_role_post(thread)
    assert c._last_role_post_id == "msg-B"
    c._begin_round()
    # Round 3: the role was dispatched but only a conductor relay followed — msg-B is kept.
    thread.append(_m("relay", "conductor-relay"))
    _arm(c, "msg-B", "Einstein")
    c._note_role_post(thread)
    assert c._last_role_post_id == "msg-B"
    assert c._role_dispatch_head is None
    assert c._role_dispatch_identity is None
    # A read with no pending dispatch changes nothing either.
    thread.append(_m("late", "Bohr"))
    c._note_role_post(thread)
    assert c._last_role_post_id == "msg-B"


def test_dispatch_head_missing_records_nothing() -> None:
    mcp = _FakeChatroomMcp()
    c = _conductor(mcp, _ScriptedDispatcher(mcp, {}))
    _arm(c, "gone", "Einstein")
    c._note_role_post([_m("other", "Einstein")])
    assert c._last_role_post_id is None


def test_last_of_several_replies_wins() -> None:
    # Two posts by the dispatched identity after one head, then a relay: the second one wins
    # (a forward scan would take msg-A).
    mcp = _FakeChatroomMcp()
    c = _conductor(mcp, _ScriptedDispatcher(mcp, {}))
    _arm(c, "h", "Einstein")
    c._note_role_post(
        [
            _m("h", "Bohr"),
            _m("msg-A", "Einstein"),
            _m("msg-B", "Einstein"),
            _m("r", "conductor-relay"),
        ]
    )
    assert c._last_role_post_id == "msg-B"


def test_post_by_another_participant_is_not_taken() -> None:
    # Dispatch to Einstein; Einstein posts msg-A, then Heisenberg independently posts msg-B: only
    # msg-A is this run's. If Einstein posted nothing, nothing is recorded.
    mcp = _FakeChatroomMcp()
    c = _conductor(mcp, _ScriptedDispatcher(mcp, {}))
    _arm(c, "h", "Einstein")
    c._note_role_post([_m("h", "Bohr"), _m("msg-A", "Einstein"), _m("msg-B", "Heisenberg")])
    assert c._last_role_post_id == "msg-A"
    c2 = _conductor(mcp, _ScriptedDispatcher(mcp, {}))
    _arm(c2, "h", "Einstein")
    c2._note_role_post([_m("h", "Bohr"), _m("msg-B", "Heisenberg"), _m("r", "conductor-relay")])
    assert c2._last_role_post_id is None


@pytest.mark.anyio
async def test_run_records_the_role_reply() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["go\n\nNEXT: human"]})
    c = _conductor(mcp, disp)
    await c.run()
    (reply,) = [m for m in mcp._messages if m["author"] == "Einstein"]
    assert c._last_role_post_id == reply["msg_id"]


@pytest.mark.anyio
async def test_run_without_role_reply_keeps_none() -> None:
    # The head is a role post of an earlier run; the role dispatched in this run posts nothing
    # (no-progress stop), so the run caused no role post and the earlier one is not taken.
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    disp = _ScriptedDispatcher(mcp, {})
    c = _conductor(mcp, disp)
    await c.run()
    assert disp.dispatches
    assert c._last_role_post_id is None


@pytest.mark.anyio
async def test_next_run_starts_empty() -> None:
    mcp = _FakeChatroomMcp()
    c = _conductor(mcp, _ScriptedDispatcher(mcp, {}))
    c._last_role_post_id = "msg-B"
    _arm(c, "msg-B", "Einstein")
    await c.run()
    assert c._last_role_post_id is None
    assert c._role_dispatch_head is None
    assert c._role_dispatch_identity is None
