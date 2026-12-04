"""T-next-line-carries-who-not-why Slice 3b, S3b-2 (Bohr msg-6523 §2 / msg-6525).

A wake naming the implementer is MALFORMED, whoever wrote the line: a fired park is posted by
``park-wake-relay`` (a machine), so such a wake always meets guard (i) and lands at the human
terminal — the second route from an agent's stop line to the human that B-5 closed for ``human``.
The rule was written for the legacy ``STOP: blocked-on … wake:<agent>`` line; that line is no
longer read (T-unified-stop-watchdog PR-3), and the same rule holds for the wake of the terminal
form ``BLOCKED-ON: <arm> <ref>`` above ``NEXT: <wake>`` (``BLOCKED_ON_BAD_WAKE``), which is what
this file pins now:

1. the parser: an implementer wake (any spelling) is refused, a proposer / naysayer wake is
   BLOCKED_ON, and acceptance follows :data:`STOP_WAKE_ROLES` for every :class:`Role`;
2. nothing is sent for it (no ``disposition``), and the park-wake tick neither parks nor wakes it,
   whoever wrote it (no author exemption): it is counted ``unclassified`` and the only post is the
   conductor's MALFORMED notice;
3. the prompt names exactly the roles the parser accepts, and its example forms still parse.
"""

from __future__ import annotations

import pytest
from test_stop_disposition_slice3 import (
    _ROSTER,
    _Gh,
    _post,
    _PostMcp,
    _TickMcp,
)

from spirrow_mindwire.conductor.disposition import body_disposition
from spirrow_mindwire.conductor.handoff import (
    STOP_WAKE_ROLES,
    MalformedHandoff,
    StopStatus,
    build_handoff_protocol_block,
    malformed_notice,
    resolve_handoff,
)
from spirrow_mindwire.magickit.gateway import MagickitChatroomGateway
from spirrow_mindwire.park_wake.decide import PARK_WAKE_RELAY_AUTHOR
from spirrow_mindwire.park_wake.runner import run_tick
from spirrow_mindwire.value_objects import Role


def _wait(ref: str, wake: str) -> str:
    return f"x\n\nBLOCKED-ON: {ref}\nNEXT: {wake}"


def _status(
    ref: str, wake: str, roster: dict[str, Role] = _ROSTER
) -> StopStatus | MalformedHandoff:
    """The stop status of a wait, or why it was refused."""
    handoff = resolve_handoff(_wait(ref, wake), roster)
    if handoff.malformed is not None:
        return handoff.malformed
    assert handoff.stop_line is not None
    return handoff.stop_line.status


def test_wake_roles_are_proposer_and_naysayer_only() -> None:
    assert STOP_WAKE_ROLES == (Role.PROPOSER, Role.NAYSAYER)
    assert Role.IMPLEMENTER not in STOP_WAKE_ROLES


@pytest.mark.parametrize("wake", ["Heisenberg", "heisenberg", "HEISENBERG"])
def test_an_implementer_wake_is_malformed(wake: str) -> None:
    assert _status("thread T-a", wake) is MalformedHandoff.BLOCKED_ON_BAD_WAKE
    assert body_disposition(_wait("thread T-a", wake), _ROSTER) is None


@pytest.mark.parametrize("wake", ["Bohr", "Einstein", "einstein"])
def test_a_proposer_or_naysayer_wake_is_still_blocked_on(wake: str) -> None:
    assert _status("thread T-a", wake) is StopStatus.BLOCKED_ON


@pytest.mark.parametrize("role", list(Role))
def test_acceptance_follows_the_wake_roles_for_every_role(role: Role) -> None:
    roster = {"Someone": role}
    expected = (
        StopStatus.BLOCKED_ON if role in STOP_WAKE_ROLES else MalformedHandoff.BLOCKED_ON_BAD_WAKE
    )
    assert _status("pr acme/w#1", "Someone", roster) is expected


@pytest.mark.anyio
async def test_gateway_sends_no_disposition_for_an_implementer_wake() -> None:
    mcp = _PostMcp()
    body = _wait("thread T-1", "Heisenberg")
    await _post(MagickitChatroomGateway(mcp, roster=_ROSTER), body)
    (call,) = mcp.calls
    assert "disposition" not in call
    assert call["content"] == body


@pytest.mark.anyio
@pytest.mark.parametrize(("author", "roles"), [("Bohr", ["proposer"]), ("human", ["human"])])
async def test_tick_neither_parks_nor_wakes_an_implementer_wake(
    author: str, roles: list[str]
) -> None:
    """No author exemption (msg-6525, Objection 2): a person's wait is refused too. A refused
    terminal form is counted ``unclassified`` whoever wrote it, and the only post is the
    conductor's MALFORMED notice (test_terminal_forms.py) — never a wake, even though the trigger
    has fired."""
    mcp = _TickMcp()
    mcp.identities[author] = roles
    mcp.thread("p", "T-a", status="resolved")  # the trigger has fired
    mcp.thread("p", "T-1", author=author, content=_wait("thread T-a", "Heisenberg"))
    report = (await run_tick(mcp=mcp, gh=_Gh({}), project="p", roster=_ROSTER)).as_dict()
    assert report["unclassified"] == ["T-1"]
    assert report["counts"]["blocked_on"] == 0
    assert report["woken"] == [] and report["held"] == []
    (post,) = mcp.posts
    assert post["thread_id"] == "T-1" and post["author"] == PARK_WAKE_RELAY_AUTHOR
    assert post["content"] == malformed_notice(MalformedHandoff.BLOCKED_ON_BAD_WAKE)


@pytest.mark.parametrize("role", list(Role))
def test_prompt_names_exactly_the_wake_roles(role: Role) -> None:
    block = build_handoff_protocol_block(role)
    taught = " or ".join(r.value for r in STOP_WAKE_ROLES)
    assert f"who holds the {taught} role" in block
    assert "never the implementer" in block
    assert "wake the proposer" in block
