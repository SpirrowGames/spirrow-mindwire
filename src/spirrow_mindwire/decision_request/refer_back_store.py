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

PR-C (rev.5, msg-14333) adds the ``project`` / ``thread_id`` columns, ``list_by_state``
and the ``recovery_records`` table; :mod:`spirrow_mindwire.decision_request.refer_back_tick`
is the only caller.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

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
    row TEXT,
    project TEXT,
    thread_id TEXT
);
CREATE TABLE IF NOT EXISTS recovery_records (
    project TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    head_msg_id TEXT NOT NULL,
    recovery_class TEXT NOT NULL,
    recovery_detail TEXT NOT NULL,
    cleared_reason TEXT,
    PRIMARY KEY (project, thread_id, head_msg_id)
);
CREATE TABLE IF NOT EXISTS compose_progress (
    project TEXT NOT NULL,
    thread_id TEXT NOT NULL,
    head_msg_id TEXT NOT NULL,
    progress_json TEXT NOT NULL,
    envelope_json TEXT,
    PRIMARY KEY (project, thread_id, head_msg_id)
);
CREATE TABLE IF NOT EXISTS refer_back_bodies (
    reservation_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    goal_msg_id TEXT,
    reason TEXT NOT NULL
)
"""

_RESERVATION_COLUMNS = (
    "id",
    "origin_head",
    "created_tick",
    "state",
    "passed_sending",
    "release_reason",
    "row",
    "project",
    "thread_id",
)

CLEAR_REASONS = frozenset({"head_moved", "recovered_ok"})
"""The only two ways a recovery record is cleared (rev.5 conditions, PR-C rev.2 §2)."""


class StoreSchemaError(RuntimeError):
    """The database holds a ``reservations`` table without the PR-C columns.

    ``CREATE TABLE IF NOT EXISTS`` does not add columns to an existing table, so a file
    created by the PR-B schema is refused rather than read wrongly (Einstein round 34,
    Obj-34-1; pinned by
    ``tests/test_refer_back_tick.py::test_old_schema_database_is_refused``). The file is
    not deleted or altered.
    """


@dataclass(frozen=True)
class RecoveryRecord:
    """One recovery record, keyed by (project, thread_id, head_msg_id)."""

    project: str
    thread_id: str
    head_msg_id: str
    recovery_class: str
    recovery_detail: str
    cleared_reason: str | None = None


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
            # Checked before any PRAGMA that writes or any DDL, so a refused file keeps
            # its schema and journal mode (pinned by
            # tests/test_refer_back_tick.py::test_old_schema_database_is_refused).
            have = {r[1] for r in conn.execute("PRAGMA table_info(reservations)")}
            missing = [c for c in _RESERVATION_COLUMNS if c not in have]
            if have and missing:
                raise StoreSchemaError(f"reservations table lacks columns {missing}")
            mode = conn.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if str(mode).lower() != "wal":
                raise sqlite3.OperationalError(f"journal_mode is {mode!r}, not 'wal'")
            conn.execute("PRAGMA synchronous=FULL")
            conn.executescript(_SCHEMA)
        except BaseException:
            conn.close()
            raise
        return conn

    def create(self, res: Reservation) -> None:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                create_conn(conn, res)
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

    def list_by_state(self, states: Iterable[PostState]) -> list[Reservation]:
        """Every reservation whose state is in ``states``, ordered by id; a plain read."""
        wanted = sorted({PostState(s).value for s in states})
        if not wanted:
            return []
        conn = self.connect()
        try:
            marks = ", ".join("?" for _ in wanted)
            rows = conn.execute(
                f"SELECT {', '.join(_RESERVATION_COLUMNS)} FROM reservations"
                f" WHERE state IN ({marks}) ORDER BY id",
                wanted,
            ).fetchall()
        finally:
            conn.close()
        return [_from_row(r) for r in rows]

    def ensure_recovery(self, record: RecoveryRecord) -> bool:
        """Write ``record`` unless a row for its key exists; True when it was written.

        A key that was cleared keeps its row (``cleared_reason`` set), so a later repair
        cannot bring it back (pinned by
        ``tests/test_refer_back_tick.py::test_cleared_record_is_not_restored``).
        """
        return self._in_txn(lambda conn: ensure_recovery_conn(conn, record))

    def clear_recovery(self, project: str, thread_id: str, head_msg_id: str, reason: str) -> bool:
        """Mark the key cleared for one of :data:`CLEAR_REASONS`; True when it changed.

        A key with no row gets a cleared row, so a repair after the clearing does not
        create it.
        """
        return self._in_txn(
            lambda conn: clear_recovery_conn(conn, project, thread_id, head_msg_id, reason)
        )

    def recovery_keys(self) -> set[tuple[str, str, str]]:
        """Every recovery key with a row, active or cleared; a plain read."""
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT project, thread_id, head_msg_id FROM recovery_records"
            ).fetchall()
        finally:
            conn.close()
        return {(str(a), str(b), str(c)) for a, b, c in rows}

    def active_recovery(self) -> list[RecoveryRecord]:
        """The records not cleared: the source the material and annotations rebuild from."""
        conn = self.connect()
        try:
            rows = conn.execute(
                "SELECT project, thread_id, head_msg_id, recovery_class, recovery_detail,"
                " cleared_reason FROM recovery_records WHERE cleared_reason IS NULL"
                " ORDER BY project, thread_id, head_msg_id"
            ).fetchall()
        finally:
            conn.close()
        return [RecoveryRecord(*r) for r in rows]

    def _in_txn(self, fn: Callable[[sqlite3.Connection], bool]) -> bool:
        conn = self.connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            try:
                changed = fn(conn)
                conn.execute("COMMIT")
            except BaseException:
                conn.rollback()
                raise
        finally:
            conn.close()
        return changed


# --- writes that join a transaction the caller already holds (PR-G rev.3 G-1'') -------------
# Each takes a connection inside an open ``BEGIN IMMEDIATE`` and neither begins nor commits,
# so a result's progress row and its route effect commit together. The public store methods
# above are thin wrappers that open their own transaction around them.


def create_conn(conn: sqlite3.Connection, res: Reservation) -> None:
    """Insert one reservation."""
    conn.execute(
        f"INSERT INTO reservations ({', '.join(_RESERVATION_COLUMNS)})"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            res.reservation_id,
            res.origin_head,
            res.created_tick,
            res.state.value,
            int(res.passed_sending),
            res.release_reason,
            res.row,
            res.project,
            res.thread_id,
        ),
    )


def insert_body_conn(
    conn: sqlite3.Connection,
    reservation_id: str,
    kind: str,
    goal_msg_id: str | None,
    reason: str,
) -> None:
    """Insert the text row of one reservation (G-5''): ``kind`` and ``goal_msg_id`` build the
    fixed post text, ``reason`` is the model's text and is kept only here (G-4')."""
    conn.execute(
        "INSERT INTO refer_back_bodies (reservation_id, kind, goal_msg_id, reason)"
        " VALUES (?, ?, ?, ?)",
        (reservation_id, kind, goal_msg_id, reason),
    )


def read_body_conn(
    conn: sqlite3.Connection, reservation_id: str
) -> tuple[str, str | None, str] | None:
    """The (kind, goal_msg_id, reason) of one reservation, or None when it has no text row."""
    row = conn.execute(
        "SELECT kind, goal_msg_id, reason FROM refer_back_bodies WHERE reservation_id=?",
        (reservation_id,),
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), None if row[1] is None else str(row[1]), str(row[2])


def ensure_recovery_conn(conn: sqlite3.Connection, record: RecoveryRecord) -> bool:
    """Write ``record`` unless a row for its key exists; True when it was written."""
    return (
        conn.execute(
            "INSERT OR IGNORE INTO recovery_records (project, thread_id, head_msg_id,"
            " recovery_class, recovery_detail, cleared_reason) VALUES (?, ?, ?, ?, ?, NULL)",
            (
                record.project,
                record.thread_id,
                record.head_msg_id,
                record.recovery_class,
                record.recovery_detail,
            ),
        ).rowcount
        == 1
    )


def clear_recovery_conn(
    conn: sqlite3.Connection, project: str, thread_id: str, head_msg_id: str, reason: str
) -> bool:
    """Mark the key cleared for one of :data:`CLEAR_REASONS`; True when it changed."""
    if reason not in CLEAR_REASONS:
        raise ValueError(f"unknown clear reason {reason!r}")
    return (
        conn.execute(
            "INSERT INTO recovery_records (project, thread_id, head_msg_id, recovery_class,"
            " recovery_detail, cleared_reason) VALUES (?, ?, ?, '', '', ?)"
            " ON CONFLICT (project, thread_id, head_msg_id) DO UPDATE"
            " SET cleared_reason=excluded.cleared_reason WHERE cleared_reason IS NULL",
            (project, thread_id, head_msg_id, reason),
        ).rowcount
        == 1
    )


def read_progress_conn(
    conn: sqlite3.Connection, key: tuple[str, str, str]
) -> tuple[str, str | None] | None:
    """The (progress_json, envelope_json) stored for a request key, or None."""
    row = conn.execute(
        "SELECT progress_json, envelope_json FROM compose_progress"
        " WHERE project=? AND thread_id=? AND head_msg_id=?",
        key,
    ).fetchone()
    if row is None:
        return None
    return str(row[0]), None if row[1] is None else str(row[1])


def write_progress_conn(
    conn: sqlite3.Connection,
    key: tuple[str, str, str],
    progress_json: str,
    envelope_json: str | None = None,
) -> None:
    """Upsert a request's progress; ``envelope_json`` is kept once written (O-2 replay)."""
    conn.execute(
        "INSERT INTO compose_progress (project, thread_id, head_msg_id, progress_json,"
        " envelope_json) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT (project, thread_id, head_msg_id) DO UPDATE"
        " SET progress_json=excluded.progress_json,"
        " envelope_json=COALESCE(excluded.envelope_json, compose_progress.envelope_json)",
        (*key, progress_json, envelope_json),
    )


def _read(conn: sqlite3.Connection, reservation_id: str) -> Reservation | None:
    row = conn.execute(
        f"SELECT {', '.join(_RESERVATION_COLUMNS)} FROM reservations WHERE id=?",
        (reservation_id,),
    ).fetchone()
    if row is None:
        return None
    return _from_row(row)


def _from_row(row: tuple[Any, ...]) -> Reservation:
    return Reservation(
        reservation_id=row[0],
        origin_head=row[1],
        created_tick=row[2],
        state=PostState(row[3]),
        passed_sending=bool(row[4]),
        release_reason=row[5],
        row=row[6],
        project=row[7],
        thread_id=row[8],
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
    "CLEAR_REASONS",
    "Advanced",
    "Busy",
    "RecoveryRecord",
    "ReferPostError",
    "ReservationNotFoundError",
    "ReservationStore",
    "StoreSchemaError",
    "advance",
    "clear_recovery_conn",
    "create_conn",
    "ensure_recovery_conn",
    "insert_body_conn",
    "read_body_conn",
    "read_progress_conn",
    "write_progress_conn",
]
