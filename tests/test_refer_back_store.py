"""Pins the PR-B reservation store and driver (design rev.2, msg-14307)."""

from __future__ import annotations

import multiprocessing as mp
import os
import sqlite3
import threading
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decision_request.refer_back import (
    Lookup,
    Observation,
    PostState,
    Reservation,
)
from spirrow_mindwire.decision_request.refer_back_store import (
    Advanced,
    Busy,
    ReferPostError,
    ReservationStore,
    _write,
    advance,
)

RES = Reservation(reservation_id="r1", origin_head="msg-1", created_tick=0)
R4_OBS = Observation(tick=1, head="msg-1", eligible=True)
R2_OBS = Observation(tick=1, head="msg-1", eligible=False)
R5_OBS = Observation(tick=1, head=None, eligible=True)


def _store(tmp_path: Path) -> ReservationStore:
    store = ReservationStore(tmp_path / "refer.sqlite3")
    store.create(RES)
    return store


def _no_post() -> None:
    raise AssertionError("post must not be called")


# --- spawned workers (module level so spawn can import them) -----------------


CRASH_EXIT = 73
"""Distinct from the 1 an uncaught worker exception gives (gate round 1, advisory 3)."""


def _worker(db: str, posts: str, obs: Observation, barrier: Any) -> None:
    def post() -> None:
        with open(posts, "a", encoding="utf-8") as fh:
            fh.write("post\n")

    barrier.wait(30)
    result = advance(ReservationStore(db), "r1", obs, post)
    assert isinstance(result, Advanced)


def _crashing_worker(db: str) -> None:
    def post() -> None:
        os._exit(CRASH_EXIT)

    advance(ReservationStore(db), "r1", R4_OBS, post)


def _posts(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines()) if path.exists() else 0


@pytest.mark.parametrize(
    ("other", "allowed"),
    [
        (R4_OBS, {(PostState.SENDING, 1)}),
        (R5_OBS, {(PostState.SENDING, 1)}),
        (R2_OBS, {(PostState.SENDING, 1), (PostState.RELEASED, 0)}),
    ],
)
def test_concurrent_processes_claim_r4_at_most_once(
    tmp_path: Path, other: Observation, allowed: set[tuple[PostState, int]]
) -> None:
    store = _store(tmp_path)
    posts = tmp_path / "posts.txt"
    ctx = mp.get_context("spawn")
    barrier = ctx.Barrier(2)
    procs = [
        ctx.Process(target=_worker, args=(store.path, str(posts), obs, barrier))
        for obs in (R4_OBS, other)
    ]
    try:
        for p in procs:
            p.start()
        for p in procs:
            p.join(60)
        assert [p.exitcode for p in procs] == [0, 0]
    finally:
        for p in procs:
            if p.is_alive():
                p.kill()
                p.join(10)
    final = store.get("r1")
    assert final is not None
    assert final.state is not PostState.RESERVED
    assert (final.state, _posts(posts)) in allowed


def test_stale_conditional_write_affects_no_row(tmp_path: Path) -> None:
    store = _store(tmp_path)
    assert isinstance(advance(store, "r1", R4_OBS, lambda: None), Advanced)
    conn = store.connect()
    try:
        stale = Reservation(reservation_id="r1", origin_head="msg-1", created_tick=0, row="R5")
        assert _write(conn, PostState.RESERVED, stale) == 0
    finally:
        conn.close()
    got = store.get("r1")
    assert got is not None and got.state is PostState.SENDING


def test_deadline_settles_while_post_hangs_and_late_error_changes_nothing(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    started, release = threading.Event(), threading.Event()
    calls: list[str] = []
    released: list[bool] = []
    errors: list[BaseException] = []

    def hanging_post() -> None:
        calls.append("post")
        started.set()
        released.append(release.wait(30))
        raise RuntimeError("late failure")

    def run() -> None:
        try:
            advance(store, "r1", R4_OBS, hanging_post)
        except BaseException as err:
            errors.append(err)

    t = threading.Thread(target=run)
    t.start()
    try:
        assert started.wait(30)
        settled = advance(
            store,
            "r1",
            Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
            _no_post,
        )
        assert isinstance(settled, Advanced)
        assert settled.reservation.state is PostState.UNCONFIRMED
    finally:
        release.set()
        t.join(30)
    # The post was still waiting when the row was settled (gate round 2 advisory).
    assert released == [True]
    assert calls == ["post"]
    assert len(errors) == 1 and isinstance(errors[0], ReferPostError)
    assert errors[0].reservation.state is PostState.SENDING
    got = store.get("r1")
    assert got is not None and got.state is PostState.UNCONFIRMED


def test_deadline_settles_while_post_hangs_and_late_success_returns_snapshot(
    tmp_path: Path,
) -> None:
    store = _store(tmp_path)
    started, release = threading.Event(), threading.Event()
    calls: list[str] = []
    released: list[bool] = []
    results: list[Advanced | Busy] = []

    def hanging_post() -> None:
        calls.append("post")
        started.set()
        released.append(release.wait(30))

    t = threading.Thread(target=lambda: results.append(advance(store, "r1", R4_OBS, hanging_post)))
    t.start()
    try:
        assert started.wait(30)
        settled = advance(
            store,
            "r1",
            Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
            _no_post,
        )
        assert isinstance(settled, Advanced)
        assert settled.reservation.state is PostState.UNCONFIRMED
    finally:
        release.set()
        t.join(30)
    # The post was still waiting when the row was settled (gate round 2 advisory).
    assert released == [True]
    assert calls == ["post"]
    assert len(results) == 1 and isinstance(results[0], Advanced)
    assert results[0].reservation.state is PostState.SENDING
    got = store.get("r1")
    assert got is not None and got.state is PostState.UNCONFIRMED


class _Proxy:
    def __init__(self, conn: sqlite3.Connection, fail_on: str, err: sqlite3.Error) -> None:
        self._conn, self._fail_on, self._err = conn, fail_on, err

    def execute(self, sql: str, *args: Any) -> Any:
        if sql.strip().upper() == self._fail_on:
            raise self._err
        return self._conn.execute(sql, *args)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)


class _FaultyStore(ReservationStore):
    def __init__(self, path: str, fail_on: str, code: int) -> None:
        super().__init__(path)
        err = sqlite3.OperationalError(f"injected {code}")
        err.sqlite_errorcode = code
        self._fail_on, self._err = fail_on, err

    def connect(self) -> sqlite3.Connection:
        return _Proxy(super().connect(), self._fail_on, self._err)  # type: ignore[return-value]


@pytest.mark.parametrize("code", [5, 6, 517])
def test_busy_only_at_begin_becomes_busy(tmp_path: Path, code: int) -> None:
    path = _store(tmp_path).path
    assert advance(_FaultyStore(path, "BEGIN IMMEDIATE", code), "r1", R4_OBS, _no_post) == Busy()
    with pytest.raises(sqlite3.OperationalError):
        advance(_FaultyStore(path, "COMMIT", code), "r1", R4_OBS, _no_post)
    got = ReservationStore(path).get("r1")
    assert got is not None and got.state is PostState.RESERVED


def test_other_error_at_begin_is_raised(tmp_path: Path) -> None:
    path = _store(tmp_path).path
    with pytest.raises(sqlite3.OperationalError):
        advance(_FaultyStore(path, "BEGIN IMMEDIATE", 10), "r1", R4_OBS, _no_post)


def test_real_contention_returns_busy_without_reading(tmp_path: Path) -> None:
    store = _store(tmp_path)
    holder = store.connect()
    try:
        holder.execute("BEGIN IMMEDIATE")
        quick = ReservationStore(store.path, busy_timeout_ms=50)
        assert advance(quick, "r1", R4_OBS, _no_post) == Busy()
    finally:
        holder.rollback()
        holder.close()


def test_sqlite_error_inside_post_is_a_refer_post_error(tmp_path: Path) -> None:
    store = _store(tmp_path)
    err = sqlite3.OperationalError("busy inside post")
    err.sqlite_errorcode = 5

    def post() -> None:
        raise err

    with pytest.raises(ReferPostError):
        advance(store, "r1", R4_OBS, post)
    got = store.get("r1")
    assert got is not None and got.state is PostState.SENDING


def test_connection_settings(tmp_path: Path) -> None:
    conn = _store(tmp_path).connect()
    try:
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 5000
    finally:
        conn.close()


def test_connect_refuses_a_database_without_wal() -> None:
    with pytest.raises(sqlite3.OperationalError, match="not 'wal'"):
        ReservationStore(":memory:").connect()


def test_crash_after_commit_does_not_resend(tmp_path: Path) -> None:
    store = _store(tmp_path)
    proc = mp.get_context("spawn").Process(target=_crashing_worker, args=(store.path,))
    proc.start()
    proc.join(60)
    assert proc.exitcode == CRASH_EXIT
    got = store.get("r1")
    assert got is not None and got.state is PostState.SENDING
    tick2 = advance(
        store,
        "r1",
        Observation(tick=2, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
        _no_post,
    )
    assert isinstance(tick2, Advanced) and tick2.reservation.state is PostState.SENDING
    tick3 = advance(
        store,
        "r1",
        Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
        _no_post,
    )
    assert isinstance(tick3, Advanced) and tick3.reservation.state is PostState.UNCONFIRMED
