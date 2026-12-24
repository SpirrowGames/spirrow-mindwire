"""Pins the rev.10/rev.11 refer-back posting table (msg-12890, msg-12892)."""

from __future__ import annotations

from pathlib import Path

import pytest

from spirrow_mindwire.decision_request.refer_back import (
    Lookup,
    Observation,
    PostState,
    Reservation,
    ReservationStore,
    advance,
    decide,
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


def test_post_api_is_called_at_most_once_per_reservation(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path)
    store.write(RES)
    calls: list[int] = []

    def post() -> None:
        calls.append(1)
        raise RuntimeError("response lost")

    for tick in range(1, 6):
        advance(store, "r1", Observation(tick=tick, head="msg-1", eligible=True), post)
    final = store.read("r1")
    assert calls == [1]
    assert final is not None and final.state is PostState.UNCONFIRMED
    assert final.passed_sending


def test_sending_is_persisted_before_the_post_api_is_called(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path)
    store.write(RES)
    seen: list[PostState] = []

    def post() -> None:
        stored = store.read("r1")
        assert stored is not None
        seen.append(stored.state)

    advance(store, "r1", Observation(tick=1, head="msg-1", eligible=True), post)
    assert seen == [PostState.SENDING]


def test_stop_after_sending_persisted_never_calls_api_after_restart(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path)
    store.write(SENDING)
    calls: list[int] = []
    for tick in range(1, 4):
        ReservationStore(tmp_path)  # restart
        advance(
            store,
            "r1",
            Observation(tick=tick, head="msg-1", eligible=True),
            lambda: calls.append(1),
        )
    final = store.read("r1")
    assert calls == []
    assert final is not None and final.state is PostState.UNCONFIRMED and final.passed_sending


def test_terminal_reservation_is_not_advanced(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path)
    done = Reservation(
        reservation_id="r1", origin_head="msg-1", created_tick=0, state=PostState.CONFIRMED
    )
    store.write(done)
    assert (
        advance(store, "r1", Observation(tick=9, head="msg-2", eligible=True), lambda: None) == done
    )
