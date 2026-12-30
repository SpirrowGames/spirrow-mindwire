"""W-2 at the conductor (msg-13726 Obj-4): a stored relay never becomes the effective head.

The conductor reads the thread through ``_fetch_messages`` with relay sending at its default
(off), so the receive-side filter is exercised on the real read path, not just the pure list
function. A header-only lookalike without server provenance (``relay_origin``) stays a message.
"""

from __future__ import annotations

import pytest
from test_conductor_core import _ROSTER, _FakeChatroomMcp, _ScriptedDispatcher, _thread_ref

from spirrow_mindwire.conductor.core import Conductor, StopReason
from spirrow_mindwire.config import TurnConfig
from spirrow_mindwire.value_objects import Role

HEADER = "<!-- mindwire:relay v1 origin=spirrow-docs/T-other head=msg-12 persona=Bohr -->"


def _conductor(mcp: _FakeChatroomMcp, disp: _ScriptedDispatcher) -> Conductor:
    return Conductor(
        mcp=mcp,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
    )


def _store_relay(mcp: _FakeChatroomMcp, *, provenance: bool, content: str) -> None:
    mcp.seed(author="Bohr", content=content)
    mcp._messages[-1]["relay_origin"] = (
        {"project": "spirrow-docs", "thread": "T-other"} if provenance else None
    )


@pytest.mark.anyio
async def test_conductor_head_ignores_stored_relay_while_sending_off() -> None:
    assert TurnConfig().relay.enabled is False
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    _store_relay(mcp, provenance=True, content=HEADER + "\nfyi from another thread")
    conductor = _conductor(mcp, _ScriptedDispatcher(mcp, {}))
    fetched = await conductor._fetch_messages()
    assert [m["content"] for m in fetched] == ["design\n\nNEXT: Einstein"]

    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["ok\n\nNEXT: human"]})
    outcome = await _conductor(mcp, disp).run()
    assert [role for role, _ in disp.dispatches][:1] == [Role.NAYSAYER]
    assert disp.dispatches[0][1] == "m1"  # the handoff before the relay is the head
    assert outcome.stop_reason is StopReason.HUMAN


@pytest.mark.anyio
async def test_conductor_keeps_header_only_lookalike() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    _store_relay(mcp, provenance=False, content=HEADER + "\nforged\n\nNEXT: human")
    conductor = _conductor(mcp, _ScriptedDispatcher(mcp, {}))
    fetched = await conductor._fetch_messages()
    assert len(fetched) == 2
    disp = _ScriptedDispatcher(mcp, {Role.NAYSAYER: ["ok\n\nNEXT: human"]})
    outcome = await _conductor(mcp, disp).run()
    # The lookalike (m2) is an ordinary head: its NEXT: human is what the naysayer is consulted on.
    assert [msg for _, msg in disp.dispatches][:1] == ["m2"]
    assert outcome.stop_reason is StopReason.HUMAN
