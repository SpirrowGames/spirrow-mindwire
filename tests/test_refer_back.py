"""Pins the rev.10/rev.11 refer-back posting table (msg-12890, msg-12892)."""

from __future__ import annotations

import pytest

from spirrow_mindwire.decision_request.refer_back import (
    NON_TERMINAL,
    Lookup,
    Observation,
    PostState,
    Reservation,
    decide,
    may_reserve,
    outcome,
)

RES = Reservation(reservation_id="r1", origin_head="msg-1", created_tick=0)


@pytest.mark.parametrize(
    ("obs", "state", "row"),
    [
        (Observation(tick=1, head="msg-2", eligible=True), PostState.SUPERSEDED, "R1"),
        (Observation(tick=5, head="msg-2", eligible=False), PostState.SUPERSEDED, "R1"),
        (Observation(tick=1, head="msg-1", eligible=False), PostState.RELEASED, "R2"),
        (Observation(tick=3, head="msg-1", eligible=False), PostState.RELEASED, "R2"),
        (Observation(tick=3, head=None, eligible=True), PostState.RELEASED, "R3"),
        (Observation(tick=1, head="msg-1", eligible=True), PostState.SENDING, "R4"),
        (Observation(tick=1, head=None, eligible=True), PostState.RESERVED, "R5"),
    ],
)
def test_reserved_rows_in_order(obs: Observation, state: PostState, row: str) -> None:
    nxt = decide(RES, obs)
    assert (nxt.state, nxt.row) == (state, row)


def test_r3_deadline_before_send_releases_with_send_failed_and_returns_slot() -> None:
    nxt = decide(RES, Observation(tick=3, head="msg-1", eligible=True))
    assert nxt.release_reason == "send_failed"
    out = outcome(nxt)
    assert out is not None and out.slot_returned
    assert out.recovery == ("refer_post_failed", "send_failed")


def test_r2_ineligible_returns_slot_and_retries_compose_without_recovery() -> None:
    out = outcome(decide(RES, Observation(tick=1, head="msg-1", eligible=False)))
    assert out is not None and out.slot_returned and out.retry_compose
    assert out.recovery is None


SENDING = Reservation(
    reservation_id="r1",
    origin_head="msg-1",
    created_tick=0,
    state=PostState.SENDING,
    passed_sending=True,
)


@pytest.mark.parametrize(
    ("obs", "state", "row"),
    [
        (
            Observation(tick=5, head="msg-9", eligible=False, lookup=Lookup.FOUND),
            PostState.CONFIRMED,
            "S1",
        ),
        (
            Observation(tick=3, head="msg-9", eligible=False, lookup=Lookup.NOT_FOUND),
            PostState.UNCONFIRMED,
            "S2",
        ),
        (
            Observation(tick=3, head=None, eligible=True, lookup=Lookup.UNKNOWN),
            PostState.UNCONFIRMED,
            "S2",
        ),
        (
            Observation(tick=1, head="msg-9", eligible=False, lookup=Lookup.NOT_FOUND),
            PostState.SENDING,
            "S3",
        ),
    ],
)
def test_sending_rows_never_release_or_supersede(
    obs: Observation, state: PostState, row: str
) -> None:
    nxt = decide(SENDING, obs)
    assert (nxt.state, nxt.row) == (state, row)
    assert nxt.state not in (PostState.RELEASED, PostState.SUPERSEDED)


def test_unconfirmed_keeps_slot_and_records_post_unconfirmable() -> None:
    out = outcome(decide(SENDING, Observation(tick=3, head="msg-1", eligible=True)))
    assert out is not None and not out.slot_returned
    assert out.recovery == ("refer_post_failed", "post_unconfirmable")


def _run(res: Reservation, observations: list[Observation]) -> list[Reservation]:
    """Apply the table tick by tick, stopping at a terminal state."""
    seen = [res]
    for obs in observations:
        if seen[-1].state not in NON_TERMINAL:
            break
        seen.append(decide(seen[-1], obs))
    return seen


@pytest.mark.parametrize(
    "observations",
    [
        [Observation(tick=t, head="msg-1", eligible=True) for t in range(1, 7)],
        [
            Observation(tick=t, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND)
            for t in range(1, 7)
        ],
        [Observation(tick=t, head=None, eligible=True, lookup=Lookup.UNKNOWN) for t in range(1, 7)],
        [Observation(tick=t, head="msg-1", eligible=t != 2) for t in range(1, 7)],
    ],
)
def test_sending_is_entered_once_and_never_left_for_reserved(
    observations: list[Observation],
) -> None:
    states = [r.state for r in _run(RES, observations)]
    entries = [
        i
        for i in range(1, len(states))
        if states[i - 1] is PostState.RESERVED and states[i] is PostState.SENDING
    ]
    assert len(entries) <= 1
    if entries:
        assert PostState.RESERVED not in states[entries[0] :]


def test_emergency_stop_while_sending_never_releases() -> None:
    """rev.10 §7: an emergency stop in ``sending`` ends confirmed or unconfirmed."""
    final = _run(SENDING, [Observation(tick=t, head="msg-1", eligible=False) for t in range(1, 4)])[
        -1
    ]
    assert final.state is PostState.UNCONFIRMED
    found = decide(SENDING, Observation(tick=1, head="msg-1", eligible=False, lookup=Lookup.FOUND))
    assert found.state is PostState.CONFIRMED


def test_late_post_after_unconfirmed_neither_resends_nor_rereserves() -> None:
    """rev.10 §7: a lost response, deadline, then R appears late (stale or not)."""
    seen = _run(
        RES,
        [
            Observation(tick=1, head="msg-1", eligible=True),
            Observation(tick=2, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
            Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
        ],
    )
    unconfirmed = seen[-1]
    assert unconfirmed.state is PostState.UNCONFIRMED
    assert [r.state for r in seen].count(PostState.SENDING) >= 1
    # The late post R appears after the deadline (gate round 3, advisory 2): the
    # terminal reservation is unchanged, so it neither confirms, resends nor re-reserves.
    late = decide(
        unconfirmed, Observation(tick=4, head="msg-7", eligible=True, lookup=Lookup.FOUND)
    )
    assert late == unconfirmed
    out = outcome(late)
    assert out is not None and not out.slot_returned
    assert not may_reserve("msg-1", [late])


def test_may_reserve_blocks_only_open_confirmed_unconfirmed() -> None:
    def at(state: PostState) -> Reservation:
        return Reservation(reservation_id="x", origin_head="msg-1", created_tick=0, state=state)

    for state in (
        PostState.RESERVED,
        PostState.SENDING,
        PostState.CONFIRMED,
        PostState.UNCONFIRMED,
    ):
        assert not may_reserve("msg-1", [at(state)])
    for state in (PostState.RELEASED, PostState.SUPERSEDED):
        assert may_reserve("msg-1", [at(state)])
    assert may_reserve("msg-2", [at(PostState.CONFIRMED)])


def test_released_ineligible_then_new_reservation_posts() -> None:
    """rev.9 §7: released(ineligible), the stop lifts, a second attempt reserves and posts."""
    first = decide(RES, Observation(tick=1, head="msg-1", eligible=False))
    assert first.state is PostState.RELEASED
    assert may_reserve("msg-1", [first])
    second = Reservation(reservation_id="r2", origin_head="msg-1", created_tick=2)
    nxt = decide(second, Observation(tick=3, head="msg-1", eligible=True))
    assert (nxt.state, nxt.row) == (PostState.SENDING, "R4")
