"""The per-claim end-of-run notice kind of every held identity claim (T48 increment A2b-1b).

Bohr msg-14758 / msg-14844, Einstein msg-14759 advisories 1-2 and the go on msg-14844 advisory 2:
the board end's ``exit_confirmed`` is recorded per identity, joined to each held claim through
the identity it was taken for, and classified once per claim by ``held_notice_kind``. The cleanup
state ``_end_board_session`` returns is unchanged. Nothing reads the kinds yet (A2b-2).

The tests built on ``_setup`` hold four claims: one whose exit is confirmed (A), one whose exit
is not (C), one with no session but a not-started proof (B), and one with no session and no proof
(D). The board ends them in the order C, A while the held claims are listed A, B, C, D, so a join
by position instead of by request id would misclassify them. The real-gate test builds its own
conductor and checks the request-id-to-identity map, that no identity holds two claims, and that
every held claim got a kind.

| test | how the run ends |
|---|---|
| test_kinds_by_request_id_after_normal_end | normal end (board end of a returned run) |
| test_kinds_by_request_id_after_raised_end | raised run (end attempt on a snapshot) |
| test_kinds_by_request_id_after_raised_run | raised ``run()`` (classification after cleanup) |
| test_kind_failure_keeps_original_exception | raised run whose classification also raises |
| test_late_cleanup_writes_only_its_own_run_exits | raised run; cleanup outlives it |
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
from spirrow_mindwire.identity.claim_gate import (
    ClaimDecision,
    HeldClaim,
    NoticeKind,
    NotStartedProof,
)
from spirrow_mindwire.value_objects import HealthStatus, Role, SessionHandle, SessionState

_EXPECTED = {
    "rid-A": NoticeKind.EXIT_CONFIRMED,
    "rid-B": NoticeKind.NOT_STARTED,
    "rid-C": NoticeKind.EXIT_UNCONFIRMED,
    "rid-D": NoticeKind.EXIT_UNCONFIRMED,
}


def _held(not_started: NotStartedProof | None = None) -> HeldClaim:
    # ``held_notice_kind`` reads only ``not_started``; the decision is not consulted.
    return HeldClaim(decision=cast(ClaimDecision, None), not_started=not_started)


def _setup(gate: asyncio.Event | None = None) -> tuple[Conductor, dict[str, SessionHandle]]:
    chat = _human_to_implementer()
    disp = _Dispatcher(chat, _REPLIES)

    async def _health(handle: SessionHandle) -> HealthStatus:
        if gate is not None:
            await gate.wait()
        return HealthStatus(
            state=SessionState.HALTED,
            last_active_at=_TS,
            error=None,
            details={},
            exit_confirmed=handle.instance_id == "A",
        )

    disp.health = _health  # type: ignore[method-assign]
    conductor = _conductor(chat, disp, _BoardMcp(), [])
    # Board order C, A; held order A, B, C, D (B and D were never given a board row or a session;
    # only B carries a proof that nothing started).
    conductor._board_claims = {"C": _claim("C", _UUID_C), "A": _claim("A", _UUID_A)}
    conductor._held_claims = {
        "rid-A": _held(),
        "rid-B": _held(NotStartedProof.BOARD_REFUSED),
        "rid-C": _held(),
        "rid-D": _held(),
    }
    conductor._held_identities = {"rid-A": "A", "rid-B": "B", "rid-C": "C", "rid-D": "D"}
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


def test_kinds_by_request_id_after_raised_run() -> None:
    # Through ``run()`` itself: the raised path must classify after its cleanup.
    conductor, handles = _setup()

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        raise _RoundsError("A")

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    with pytest.raises(_RoundsError, match="A"):
        asyncio.run(conductor.run())
    assert conductor._run_exits == {"C": False, "A": True}
    assert conductor._held_claim_kinds == _EXPECTED


def test_kind_failure_keeps_original_exception(monkeypatch: pytest.MonkeyPatch) -> None:
    conductor, handles = _setup()
    calls: list[Any] = []

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        raise _RoundsError("A")

    def _kind_boom(**kw: Any) -> NoticeKind:
        calls.append(kw)
        raise ValueError("B")

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    monkeypatch.setattr(core_mod, "held_notice_kind", _kind_boom)
    with pytest.raises(_RoundsError, match="A"):
        asyncio.run(conductor.run())
    # The classifier did run (and raise B); the caller still got A.
    assert calls
    assert conductor._held_claim_kinds == {}


def test_late_cleanup_writes_only_its_own_run_exits() -> None:
    gate = asyncio.Event()
    conductor, sessions = _setup(gate)

    async def _scenario() -> tuple[dict[str, bool | None], dict[str, bool | None]]:
        task, _claims, _states = conductor._start_abort_cleanup(sessions)
        assert task is not None
        # The task is created but has not run yet, so it has not selected an exit dict: a later
        # run begins now, and the attempt is then held in its health read until released.
        first_run = conductor._run_exits
        conductor._run_exits = {}
        later_run = conductor._run_exits
        await asyncio.sleep(0)
        gate.set()
        await task
        return first_run, later_run

    first_run, later_run = asyncio.run(_scenario())
    assert first_run == {"C": False, "A": True}
    assert later_run == {}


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
