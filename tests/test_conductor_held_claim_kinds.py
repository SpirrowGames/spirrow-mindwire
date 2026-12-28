"""The per-claim end-of-run notice kind of every held identity claim (T48 increment A2b-1b).

Bohr msg-14758 / msg-14844, Einstein msg-14759 advisories 1-2 and the go on msg-14844 advisory 2:
the board end's ``exit_confirmed`` is recorded per identity, joined to each held claim through
the identity it was taken for, and classified once per claim by ``held_notice_kind``. The cleanup
state ``_end_board_session`` returns is unchanged. Nothing reads the kinds yet (A2b-2).

Each test holds three claims: one whose exit is confirmed (A), one whose exit is not (C), and
one with no session at all (B). The board ends them in the order C, A while the held claims are
listed A, B, C, so a join by position instead of by request id would misclassify them.

| test | how the run ends |
|---|---|
| test_kinds_by_request_id_after_normal_end | normal end (board end of a returned run) |
| test_kinds_by_request_id_after_raised_end | raised run (end attempt on a snapshot) |
| test_kind_failure_keeps_original_exception | raised run whose classification also raises |
| test_run_maps_each_held_claim_to_its_identity | normal end (real run with the identity gate) |
"""

from __future__ import annotations

import asyncio
from typing import Any, cast

import pytest
from test_conductor_session_board_wiring import (
    _REPLIES,
    _TS,
    _UUID_A,
    _UUID_C,
    _BoardMcp,
    _claim,
    _conductor,
    _conductor_with_identity_gate,
    _Dispatcher,
    _handle,
    _human_to_implementer,
    _identity_gate,
)

from spirrow_mindwire.conductor import core as core_mod
from spirrow_mindwire.conductor.core import Conductor, _CleanupClaimState
from spirrow_mindwire.identity.claim_gate import ClaimDecision, HeldClaim, NoticeKind
from spirrow_mindwire.value_objects import HealthStatus, Role, SessionHandle, SessionState

_EXPECTED = {
    "rid-A": NoticeKind.EXIT_CONFIRMED,
    "rid-B": NoticeKind.EXIT_UNCONFIRMED,
    "rid-C": NoticeKind.EXIT_UNCONFIRMED,
}


def _held() -> HeldClaim:
    # ``held_notice_kind`` reads only ``not_started``; the decision is not consulted.
    return HeldClaim(decision=cast(ClaimDecision, None))


def _setup() -> tuple[Conductor, dict[str, SessionHandle]]:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)

    async def _health(handle: SessionHandle) -> HealthStatus:
        return HealthStatus(
            state=SessionState.HALTED,
            last_active_at=_TS,
            error=None,
            details={},
            exit_confirmed=handle.instance_id == "A",
        )

    disp.health = _health  # type: ignore[method-assign]
    conductor = _conductor(chat, disp, _BoardMcp(), [])
    # Board order C, A; held order A, B, C (B was never given a board row or a session).
    conductor._board_claims = {"C": _claim("C", _UUID_C), "A": _claim("A", _UUID_A)}
    conductor._held_claims = {"rid-A": _held(), "rid-B": _held(), "rid-C": _held()}
    conductor._held_identities = {"rid-A": "A", "rid-B": "B", "rid-C": "C"}
    sessions = {"C": _handle("C", Role.PROPOSER), "A": _handle("A", Role.IMPLEMENTER)}
    return conductor, sessions


def test_kinds_by_request_id_after_normal_end() -> None:
    conductor, sessions = _setup()
    asyncio.run(conductor._end_board_sessions(sessions))
    conductor._record_held_claim_kinds()
    assert conductor._run_exits == {"C": False, "A": True}
    assert conductor._held_claim_kinds == _EXPECTED
    # The existing cleanup bookkeeping is unchanged: both claims settled one way or the other.
    assert conductor._board_claims == {}


def test_kinds_by_request_id_after_raised_end() -> None:
    conductor, sessions = _setup()
    captured: dict[str, _CleanupClaimState] = {}
    original = conductor._await_board_cleanup

    async def _spy(task: Any, claims: Any, states: dict[str, _CleanupClaimState]) -> None:
        await original(task, claims, states)
        captured.update(states)

    conductor._await_board_cleanup = _spy  # type: ignore[method-assign]
    asyncio.run(conductor._end_board_sessions_after_raise(sessions))
    conductor._record_held_claim_kinds()
    assert conductor._run_exits == {"C": False, "A": True}
    assert conductor._held_claim_kinds == _EXPECTED
    assert captured == {
        "C": _CleanupClaimState.LEFT_OPEN_UNCONFIRMED,
        "A": _CleanupClaimState.SETTLED,
    }


class _RoundsError(RuntimeError):
    pass


def test_kind_failure_keeps_original_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    conductor, _ = _setup()

    async def _rounds(sessions: Any) -> Any:
        raise _RoundsError("A")

    def _kind_boom(**_: Any) -> NoticeKind:
        raise ValueError("B")

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    monkeypatch.setattr(core_mod, "held_notice_kind", _kind_boom)
    with pytest.raises(_RoundsError):
        asyncio.run(conductor.run())
    assert conductor._held_claim_kinds == {}


def test_run_maps_each_held_claim_to_its_identity(tmp_path: Any) -> None:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)
    gate, _ = _identity_gate(tmp_path, {"state": "active", "claim_id": "c-1"})
    conductor = _conductor_with_identity_gate(chat, disp, gate)
    asyncio.run(conductor.run())
    assert conductor._held_claims
    assert set(conductor._held_identities) == set(conductor._held_claims)
    # One claim per identity per run (msg-14759 advisory 1).
    identities = list(conductor._held_identities.values())
    assert len(identities) == len(set(identities))
    assert set(conductor._held_claim_kinds) == set(conductor._held_claims)
