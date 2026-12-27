"""PR-G rev.3 G-1'' / G-5': connection-level store writes and the added tables.

Thread: T-decision-composer-prompt-v4-question-etiquette (msg-14491, msg-14496).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from spirrow_mindwire.decision_request.refer_back import PostState, Reservation
from spirrow_mindwire.decision_request.refer_back_store import (
    RecoveryRecord,
    ReservationStore,
    clear_recovery_conn,
    create_conn,
    ensure_recovery_conn,
    insert_body_conn,
    read_body_conn,
    read_progress_conn,
    write_progress_conn,
)

KEY = ("p", "T-1", "msg-1")


def _res(rid: str = "r1") -> Reservation:
    return Reservation(
        reservation_id=rid, origin_head="msg-1", created_tick=0, project="p", thread_id="T-1"
    )


def _rec() -> RecoveryRecord:
    return RecoveryRecord("p", "T-1", "msg-1", "compose_failed", "validation")


def test_writes_in_one_transaction_commit_together(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path / "rb.sqlite3")
    conn = store.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        write_progress_conn(conn, KEY, '{"attempts": []}', '{"e": 1}')
        create_conn(conn, _res())
        insert_body_conn(conn, "r1", "means_only", "msg-9", "local reason")
        assert ensure_recovery_conn(conn, _rec())
        conn.execute("COMMIT")
    finally:
        conn.close()
    assert store.get("r1") is not None
    conn = store.connect()
    try:
        assert read_body_conn(conn, "r1") == ("means_only", "msg-9", "local reason")
        assert read_progress_conn(conn, KEY) == ('{"attempts": []}', '{"e": 1}')
    finally:
        conn.close()
    assert len(store.active_recovery()) == 1


def test_rollback_leaves_no_progress_reservation_or_body(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path / "rb.sqlite3")
    conn = store.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        write_progress_conn(conn, KEY, '{"attempts": []}')
        create_conn(conn, _res())
        insert_body_conn(conn, "r1", "means_only", None, "x")
        conn.rollback()
    finally:
        conn.close()
    assert store.get("r1") is None
    conn = store.connect()
    try:
        assert read_body_conn(conn, "r1") is None
        assert read_progress_conn(conn, KEY) is None
    finally:
        conn.close()


def test_progress_update_keeps_the_saved_envelope(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path / "rb.sqlite3")
    conn = store.connect()
    try:
        write_progress_conn(conn, KEY, "a", '{"saved": true}')
        write_progress_conn(conn, KEY, "b")
        assert read_progress_conn(conn, KEY) == ("b", '{"saved": true}')
    finally:
        conn.close()


def test_clear_recovery_conn_refuses_unknown_reason(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path / "rb.sqlite3")
    conn = store.connect()
    try:
        with pytest.raises(ValueError):
            clear_recovery_conn(conn, "p", "T-1", "msg-1", "whatever")
        assert clear_recovery_conn(conn, "p", "T-1", "msg-1", "recovered_ok")
        assert not ensure_recovery_conn(conn, _rec())
    finally:
        conn.close()


def test_pr_c_database_with_a_reservation_still_opens_and_keeps_it(tmp_path: Path) -> None:
    """G-5': the added tables do not change the DB's version (Obj-35-5)."""
    path = tmp_path / "rb.sqlite3"
    conn = sqlite3.connect(path)
    conn.executescript(
        "CREATE TABLE reservations (id TEXT PRIMARY KEY, origin_head TEXT NOT NULL,"
        " created_tick INTEGER NOT NULL, state TEXT NOT NULL, passed_sending INTEGER NOT NULL,"
        " release_reason TEXT, row TEXT, project TEXT, thread_id TEXT);"
        "CREATE TABLE recovery_records (project TEXT NOT NULL, thread_id TEXT NOT NULL,"
        " head_msg_id TEXT NOT NULL, recovery_class TEXT NOT NULL,"
        " recovery_detail TEXT NOT NULL, cleared_reason TEXT,"
        " PRIMARY KEY (project, thread_id, head_msg_id));"
        "INSERT INTO reservations VALUES ('r1', 'msg-1', 0, 'reserved', 0, NULL, NULL, 'p', 'T-1');"
    )
    conn.commit()
    conn.close()
    store = ReservationStore(path)
    got = store.get("r1")
    assert got is not None and got.state is PostState.RESERVED
    conn = store.connect()
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        assert {"compose_progress", "refer_back_bodies"} <= names
        assert read_body_conn(conn, "r1") is None
    finally:
        conn.close()
