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
        store = ReservationStore(tmp_path)  # restart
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


def test_emergency_stop_while_sending_never_releases(tmp_path: Path) -> None:
    """rev.10 §7: an emergency stop in ``sending`` ends confirmed or unconfirmed."""
    store = ReservationStore(tmp_path)
    store.write(SENDING)
    for tick in range(1, 4):
        advance(store, "r1", Observation(tick=tick, head="msg-1", eligible=False), lambda: None)
    final = store.read("r1")
    assert final is not None and final.state is PostState.UNCONFIRMED
    found = decide(SENDING, Observation(tick=1, head="msg-1", eligible=False, lookup=Lookup.FOUND))
    assert found.state is PostState.CONFIRMED


def test_late_post_after_unconfirmed_neither_resends_nor_rereserves(tmp_path: Path) -> None:
    """rev.10 §7: a lost response, deadline, then R appears late (stale or not)."""
    store = ReservationStore(tmp_path)
    store.write(RES)
    calls: list[int] = []
    advance(store, "r1", Observation(tick=1, head="msg-1", eligible=True), lambda: calls.append(1))
    for tick in (2, 3):
        advance(
            store,
            "r1",
            Observation(tick=tick, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
            lambda: calls.append(1),
        )
    late = advance(
        store,
        "r1",
        Observation(tick=4, head="msg-7", eligible=True, lookup=Lookup.FOUND),
        lambda: calls.append(1),
    )
    assert late.state is PostState.UNCONFIRMED
    assert calls == [1]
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


def test_released_ineligible_then_new_reservation_posts(tmp_path: Path) -> None:
    """rev.9 §7: released(ineligible), the stop lifts, a second attempt reserves and posts."""
    first = decide(RES, Observation(tick=1, head="msg-1", eligible=False))
    assert first.state is PostState.RELEASED
    assert may_reserve("msg-1", [first])
    store = ReservationStore(tmp_path)
    store.write(Reservation(reservation_id="r2", origin_head="msg-1", created_tick=2))
    calls: list[int] = []
    nxt = advance(
        store, "r2", Observation(tick=3, head="msg-1", eligible=True), lambda: calls.append(1)
    )
    assert nxt.state is PostState.SENDING and calls == [1]


@pytest.mark.parametrize("bad", ["../other/r1", "/abs/r1", "a/b", "", "..", ".hidden", "r1\\x"])
def test_reservation_id_outside_the_store_is_refused(tmp_path: Path, bad: str) -> None:
    # PR #762 gate round 1, Obj-1-3: an id is one plain path component.
    store = ReservationStore(tmp_path / "store")
    with pytest.raises(ValueError, match="plain name"):
        store.read(bad)
    with pytest.raises(ValueError, match="plain name"):
        store.write(Reservation(reservation_id=bad, origin_head="msg-1", created_tick=0))
    assert not (tmp_path / "other").exists()


def test_failed_persistence_never_calls_post(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PR #762 gate round 1, Obj-1-2: if SENDING cannot be made durable, post is not called.
    import os

    store = ReservationStore(tmp_path)
    store.write(RES)

    def boom(fd: int) -> None:
        raise OSError("fsync failed")

    monkeypatch.setattr(os, "fsync", boom)
    calls: list[int] = []
    with pytest.raises(OSError, match="fsync failed"):
        advance(
            store, "r1", Observation(tick=1, head="msg-1", eligible=True), lambda: calls.append(1)
        )
    assert calls == []
    stored = store.read("r1")
    assert stored is not None and stored.state is PostState.RESERVED


def test_concurrent_advance_posts_once_and_keeps_sending(tmp_path: Path) -> None:
    # PR #762 gate round 1, Obj-1-1: a second worker that ticks while the first is
    # inside its R4 post (lock held through another file handle) neither posts nor
    # writes, so it cannot restore RESERVED; afterwards the store still says SENDING.
    store = ReservationStore(tmp_path)
    other = ReservationStore(tmp_path)
    store.write(RES)
    calls: list[str] = []
    inner: list[Reservation] = []

    def post_b() -> None:
        calls.append("b")

    def post_a() -> None:
        calls.append("a")
        inner.append(advance(other, "r1", Observation(tick=1, head="msg-1", eligible=True), post_b))
        inner.append(
            advance(other, "r1", Observation(tick=1, head="msg-2", eligible=False), post_b)
        )

    advance(store, "r1", Observation(tick=1, head="msg-1", eligible=True), post_a)
    assert calls == ["a"]
    assert [r.state for r in inner] == [PostState.SENDING, PostState.SENDING]
    stored = other.read("r1")
    assert stored is not None and stored.state is PostState.SENDING


def test_lock_is_released_after_a_tick(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path)
    store.write(RES)
    advance(store, "r1", Observation(tick=1, head="msg-1", eligible=True), lambda: None)
    with ReservationStore(tmp_path).lock("r1") as held:
        assert held
