"""Durable reservation store and one-tick posting driver for a refer-back (PR-B).

Thread T-decision-composer-prompt-v4-question-etiquette, PR-B design rev.2
(msg-14307, go in msg-14306/Einstein round 29). The posting table itself is
:mod:`spirrow_mindwire.decision_request.refer_back`; this module supplies the three
driver duties that module's docstring leaves to the driver:

(a) exclusive R4 claim: every tick runs in one ``BEGIN IMMEDIATE`` transaction, so
    only one writer at a time reads and writes a reservation, and every write is
    also conditional on the state that was read (``WHERE id=? AND state=?``), so a
    stale write affects no row;
(b) ``sending`` is committed (``synchronous=FULL``) before the post API is called;
(c) only the worker whose own transaction committed R4 calls ``post()``, outside the
    transaction, so another worker can settle the deadline (S2) while a post hangs.

Contract (Einstein round 28, Obj-28-3; ADR-2026-10-09-23 §2.2 / D15): every worker
that handles a given reservation opens the same database file, on a local disk of the
same host (the Conductor host). WAL needs shared memory on one host, so network
shares and per-executor copies are not supported; a refer-back posted from a remote
executor would need the store moved to Magickit, which is a new design.

A ``post()`` error does not update the reservation (rev.2, Obj-28-2 cut): the row
stays as committed by R4 and the S1-S3 lookups and the deadline settle it. The
driver never writes ``send_failed`` itself.

Nothing in ``src/`` or ``deploy/`` calls this module yet; PR-C connects it.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from spirrow_mindwire.decision_request.refer_back import (
    Observation,
    PostState,
    Reservation,
    decide,
)

BUSY_TIMEOUT_MS = 5000
SQLITE_BUSY = 5
SQLITE_LOCKED = 6

_SCHEMA = """
CREATE TABLE IF NOT EXISTS reservations (
    id TEXT PRIMARY KEY,
    origin_head TEXT NOT NULL,
    created_tick INTEGER NOT NULL,
    state TEXT NOT NULL,
    passed_sending INTEGER NOT NULL,
    release_reason TEXT,
    row TEXT
)
"""


class ReservationNotFoundError(LookupError):
    """``advance`` was asked about a reservation id the store does not hold."""


class ReferPostError(Exception):
    """``post()`` raised after this worker committed R4.

    ``reservation`` is the snapshot this worker committed at R4 (state ``sending``).
    It is not the database's state when the error is raised: another worker may have
    settled the row in the meantime (e.g. S2 to ``unconfirmed``), as
    ``tests/test_refer_back_store.py::test_deadline_settles_while_post_hangs_and_late_error_changes_nothing``
    pins (Einstein round 29, Obj-29-2). Read the store for the current state.
    """

    def __init__(self, reservation: Reservation) -> None:
        super().__init__(f"refer-back post failed for {reservation.reservation_id}")
        self.reservation = reservation


@dataclass(frozen=True)
class Advanced:
    """The reservation was read in this tick.

    ``reservation`` is the snapshot this tick's own transaction committed (or read,
    when nothing changed). It is not necessarily the database's state when
    :func:`advance` returns: while this worker's ``post()`` runs outside the
    transaction, another worker may settle the row (e.g. S2 to ``unconfirmed``), as
    ``tests/test_refer_back_store.py::test_deadline_settles_while_post_hangs_and_late_success_returns_snapshot``
    pins (PR #768 gate round 1, Obj-1-1). Read the store for the current state.
    """

    reservation: Reservation


@dataclass(frozen=True)
class Busy:
    """The tick could not start its transaction, so it never read the reservation."""


def _is_busy(err: sqlite3.Error) -> bool:
    code = getattr(err, "sqlite_errorcode", None)
    return isinstance(code, int) and (code & 0xFF) in (SQLITE_BUSY, SQLITE_LOCKED)


class ReservationStore:
    """One SQLite file holding refer-back reservations."""

    def __init__(self, path: Path | str, *, busy_timeout_ms: int = BUSY_TIMEOUT_MS) -> None:
        self.path = str(path)
        self.busy_timeout_ms = busy_timeout_ms

    def connect(self) -> sqlite3.Connection:
        """Open a connection with the store's settings; every connection goes here.

        Raises when the database does not accept WAL (pinned by
        ``tests/test_refer_back_store.py::test_connect_refuses_a_database_without_wal``).
        """
        conn = sqlite3.connect(self.path, isolation_level=None, timeout=self.busy_timeout_ms / 1000)
        try:
            conn.execute(f"PRAGMA busy_timeout={int(self.busy_timeout_ms)}")
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise sqlite3.OperationalError(f"journal_mode is {mode!r}, not 'wal'")
            conn.execute("PRAGMA synchronous=FULL")
            conn.execute(_SCHEMA)
        except BaseException:
            conn.close()
            raise
        return conn

    def create(self, res: Reservation) -> None:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                conn.execute(
                    "INSERT INTO reservations VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (
                        res.reservation_id,
                        res.origin_head,
                        res.created_tick,
                        res.state.value,
                        int(res.passed_sending),
                        res.release_reason,
                        res.row,
                    ),
                )
                conn.execute("COMMIT")
            except BaseException:
                conn.rollback()
                raise
        finally:
            conn.close()

    def get(self, reservation_id: str) -> Reservation | None:
        conn = self.connect()
        try:
            return _read(conn, reservation_id)
        finally:
            conn.close()


def _read(conn: sqlite3.Connection, reservation_id: str) -> Reservation | None:
    row = conn.execute(
        "SELECT id, origin_head, created_tick, state, passed_sending, release_reason, row"
        " FROM reservations WHERE id=?",
        (reservation_id,),
    ).fetchone()
    if row is None:
        return None
    return Reservation(
        reservation_id=row[0],
        origin_head=row[1],
        created_tick=row[2],
        state=PostState(row[3]),
        passed_sending=bool(row[4]),
        release_reason=row[5],
        row=row[6],
    )


def _write(conn: sqlite3.Connection, prev_state: PostState, nxt: Reservation) -> int:
    """Write ``nxt`` only if the row is still in ``prev_state``; return the row count.

    A write against a row that has moved on affects 0 rows (pinned by
    ``tests/test_refer_back_store.py::test_stale_conditional_write_affects_no_row``).
    """
    cur = conn.execute(
        "UPDATE reservations SET state=?, passed_sending=?, release_reason=?, row=?"
        " WHERE id=? AND state=?",
        (
            nxt.state.value,
            int(nxt.passed_sending),
            nxt.release_reason,
            nxt.row,
            nxt.reservation_id,
            prev_state.value,
        ),
    )
    return cur.rowcount


def advance(
    store: ReservationStore,
    reservation_id: str,
    obs: Observation,
    post: Callable[[], None],
) -> Advanced | Busy:
    """Run one tick of the posting table for one reservation.

    Returns :class:`Busy` only when ``BEGIN IMMEDIATE`` fails with SQLITE_BUSY or
    SQLITE_LOCKED (primary code, so extended codes count). Any other error there,
    and every error after the transaction started (the read, the write, the commit),
    rolls back and propagates without calling ``post()`` (Einstein round 29,
    Obj-29-1; pinned by
    ``tests/test_refer_back_store.py::test_busy_only_at_begin_becomes_busy``).
    An error from ``post()`` — a SQLite one included — is raised as
    :class:`ReferPostError` and does not update the reservation.
    """
    conn = store.connect()
    try:
        try:
            conn.execute("BEGIN IMMEDIATE")
        except sqlite3.Error as err:
            if _is_busy(err):
                return Busy()
            raise
        try:
            res = _read(conn, reservation_id)
            if res is None:
                raise ReservationNotFoundError(reservation_id)
            nxt = decide(res, obs)
            won = False
            if nxt != res:
                if _write(conn, res.state, nxt) != 1:
                    raise sqlite3.IntegrityError(
                        f"reservation {reservation_id} changed inside its own transaction"
                    )
                won = res.state is PostState.RESERVED and nxt.state is PostState.SENDING
            conn.execute("COMMIT")
        except BaseException:
            if conn.in_transaction:
                conn.rollback()
            raise
    finally:
        conn.close()
    if won:
        try:
            post()
        except Exception as err:
            raise ReferPostError(nxt) from err
    return Advanced(nxt)


__all__ = [
    "BUSY_TIMEOUT_MS",
    "Advanced",
    "Busy",
    "ReferPostError",
    "ReservationNotFoundError",
    "ReservationStore",
    "advance",
]
