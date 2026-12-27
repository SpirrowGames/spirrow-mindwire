"""Pins the PR-C refer-back tick (design rev.5, msg-14333) and its store additions."""

from __future__ import annotations

import io
import json
import multiprocessing as mp
import os
import sqlite3
from pathlib import Path

import pytest

from spirrow_mindwire.decision_request.refer_back import (
    Lookup,
    Observation,
    PostState,
    Reservation,
)
from spirrow_mindwire.decision_request.refer_back_store import (
    RecoveryRecord,
    ReservationStore,
    StoreSchemaError,
    advance,
)
from spirrow_mindwire.decision_request.refer_back_tick import (
    DB_FILENAME,
    DRIVE_REMOTE,
    NetworkPathError,
    NotWired,
    TickSummary,
    main,
    refuse_network_path,
    run_tick,
)

CRASH_EXIT = 73


def _local(_root: str) -> int:
    return 3  # DRIVE_FIXED


def _res(rid: str = "r1", head: str = "msg-1", tick: int = 0) -> Reservation:
    return Reservation(
        reservation_id=rid, origin_head=head, created_tick=tick, project="p", thread_id="T-1"
    )


def _store(tmp_path: Path, *res: Reservation) -> ReservationStore:
    store = ReservationStore(tmp_path / DB_FILENAME)
    for r in res:
        store.create(r)
    return store


class _World:
    """Fake ports: a thread head, eligibility, lookup, and a post counter."""

    def __init__(self, head: str | None = "msg-1", lookup: Lookup = Lookup.UNKNOWN) -> None:
        self.head = head
        self.lookup = lookup
        self.eligible = True
        self.posts: list[str] = []

    def observe(self, res: Reservation, tick: int) -> Observation:
        return Observation(tick=tick, head=self.head, eligible=self.eligible, lookup=self.lookup)

    def post_for(self, res: Reservation) -> None:
        self.posts.append(res.reservation_id)


def _tick(store: ReservationStore, world: _World, now: int, enabled: bool = True) -> TickSummary:
    return run_tick(store, enabled, world.observe, world.post_for, now, drive_type=_local)


def _rows(store: ReservationStore) -> list[tuple[object, ...]]:
    conn = sqlite3.connect(store.path)
    try:
        return (
            conn.execute("SELECT * FROM reservations ORDER BY id").fetchall()
            + conn.execute("SELECT * FROM recovery_records ORDER BY 1, 2, 3").fetchall()
        )
    finally:
        conn.close()


# --- store additions -------------------------------------------------------------


def test_list_by_state_returns_exactly_the_requested_states(tmp_path: Path) -> None:
    store = _store(tmp_path, _res("a"), _res("b"))
    advance(store, "b", Observation(tick=1, head="msg-1", eligible=False), lambda: None)
    assert [r.reservation_id for r in store.list_by_state([PostState.RESERVED])] == ["a"]
    assert [r.reservation_id for r in store.list_by_state([PostState.RELEASED])] == ["b"]
    assert store.list_by_state([]) == []
    got = store.list_by_state([PostState.RESERVED])[0]
    assert (got.project, got.thread_id) == ("p", "T-1")


def test_old_schema_database_is_refused(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE reservations (id TEXT PRIMARY KEY, origin_head TEXT NOT NULL,"
        " created_tick INTEGER NOT NULL, state TEXT NOT NULL, passed_sending INTEGER NOT NULL,"
        " release_reason TEXT, row TEXT)"
    )
    conn.commit()
    conn.close()

    def snapshot() -> tuple[object, ...]:
        c = sqlite3.connect(path)
        try:
            schema = c.execute("SELECT type, name, sql FROM sqlite_master ORDER BY name").fetchall()
            return (tuple(schema), c.execute("PRAGMA journal_mode").fetchone()[0])
        finally:
            c.close()

    before = snapshot()
    assert before[1] != "wal"
    with pytest.raises(StoreSchemaError):
        ReservationStore(path).connect()
    out = io.StringIO()
    assert main(["--state-dir", str(tmp_path)], drive_type=_local, out=out) == 1
    assert json.loads(out.getvalue())["error_class"] == "StoreSchemaError"
    assert path.exists()
    # Refusal changes neither the schema (no recovery_records) nor the journal mode.
    assert snapshot() == before


def test_inserts_name_their_columns_so_physical_order_does_not_matter(tmp_path: Path) -> None:
    path = tmp_path / DB_FILENAME
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE reservations (thread_id TEXT, project TEXT, row TEXT, release_reason TEXT,"
        " passed_sending INTEGER NOT NULL, state TEXT NOT NULL, created_tick INTEGER NOT NULL,"
        " origin_head TEXT NOT NULL, id TEXT PRIMARY KEY)"
    )
    conn.commit()
    conn.close()
    store = _store(tmp_path, _res())
    assert store.get("r1") == _res()


def test_ensure_recovery_is_idempotent(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rec = RecoveryRecord("p", "T-1", "msg-1", "refer_post_failed", "post_unconfirmable")
    assert store.ensure_recovery(rec) is True
    assert store.ensure_recovery(rec) is False
    assert store.active_recovery() == [rec]


def test_cleared_record_is_not_restored(tmp_path: Path) -> None:
    store = _store(tmp_path)
    rec = RecoveryRecord("p", "T-1", "msg-1", "refer_post_failed", "post_unconfirmable")
    store.ensure_recovery(rec)
    assert store.clear_recovery("p", "T-1", "msg-1", "recovered_ok") is True
    assert store.ensure_recovery(rec) is False
    assert store.active_recovery() == []
    with pytest.raises(ValueError):
        store.clear_recovery("p", "T-1", "msg-1", "other")


# --- on: advance and repair --------------------------------------------------------


def test_eligible_reservation_posts_exactly_once_over_ticks(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    world = _World()
    for now in (1, 2):
        _tick(store, world, now)
    world.lookup = Lookup.FOUND
    s = _tick(store, world, 3)
    assert world.posts == ["r1"]
    assert store.get("r1").state is PostState.CONFIRMED  # type: ignore[union-attr]
    assert s.result == "ok"
    assert store.active_recovery() == []


def test_ineligible_reservation_is_released_and_never_posted(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    world = _World()
    world.eligible = False
    s = _tick(store, world, 1)
    assert world.posts == []
    assert store.get("r1").state is PostState.RELEASED  # type: ignore[union-attr]
    assert s.entries[0]["result"] == "advanced"
    assert store.active_recovery() == []


def test_post_error_is_logged_by_class_and_row_stays_sending(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    world = _World()

    def boom(_res: Reservation) -> None:
        raise ConnectionError("secret detail")

    s = run_tick(store, True, world.observe, boom, 1, drive_type=_local)
    assert s.entries[0]["result"] == "post_error"
    assert s.entries[0]["error_class"] == "ConnectionError"
    assert "secret detail" not in json.dumps(s.to_dict())
    assert store.get("r1").state is PostState.SENDING  # type: ignore[union-attr]
    assert s.result == "ok"


def test_unexpected_error_marks_the_tick_failed(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    world = _World()

    def bad_observe(_res: Reservation, _tick: int) -> Observation:
        raise RuntimeError("internal detail")

    s = run_tick(store, True, bad_observe, world.post_for, 1, drive_type=_local)
    assert (s.result, s.error_class) == ("error", "RuntimeError")
    assert s.entries[0]["result"] == "error"
    assert "internal detail" not in json.dumps(s.to_dict())
    assert world.posts == []
    assert store.get("r1").state is PostState.RESERVED  # type: ignore[union-attr]


def test_busy_is_logged_and_not_a_failure(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    world = _World()
    blocker = store.connect()
    blocker.execute("BEGIN IMMEDIATE")
    try:
        fast = ReservationStore(store.path, busy_timeout_ms=50)
        s = run_tick(fast, True, world.observe, world.post_for, 1, drive_type=_local)
    finally:
        blocker.rollback()
        blocker.close()
    assert [e["result"] for e in s.entries] == ["busy"]
    assert s.result == "ok"
    assert world.posts == []


def _settle_s2_then_crash(path: str) -> None:
    store = ReservationStore(path)
    advance(store, "r1", Observation(tick=1, head="msg-1", eligible=True), lambda: None)
    advance(
        store,
        "r1",
        Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
        lambda: None,
    )
    os._exit(CRASH_EXIT)


def test_crash_after_s2_commit_is_repaired_next_tick_without_posting(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    proc = mp.get_context("spawn").Process(target=_settle_s2_then_crash, args=(store.path,))
    proc.start()
    proc.join(60)
    assert proc.exitcode == CRASH_EXIT
    assert store.get("r1").state is PostState.UNCONFIRMED  # type: ignore[union-attr]
    assert store.active_recovery() == []
    world = _World(lookup=Lookup.NOT_FOUND)
    before = _rows(store)[:1]
    s = _tick(store, world, 4)
    assert [e["result"] for e in s.entries] == ["restored"]
    assert world.posts == []
    assert _rows(store)[:1] == before
    assert [(r.head_msg_id, r.recovery_detail) for r in store.active_recovery()] == [
        ("msg-1", "post_unconfirmable")
    ]
    s2 = _tick(store, world, 5)
    assert s2.entries == []
    assert len(store.active_recovery()) == 1


def test_repair_skips_when_head_moved(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    advance(store, "r1", Observation(tick=1, head="msg-1", eligible=True), lambda: None)
    advance(
        store,
        "r1",
        Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
        lambda: None,
    )
    world = _World(head="msg-2")
    s = _tick(store, world, 4)
    assert s.entries == []
    assert store.active_recovery() == []


def test_repair_does_not_revive_after_same_head_recovered_ok(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    advance(store, "r1", Observation(tick=1, head="msg-1", eligible=True), lambda: None)
    advance(
        store,
        "r1",
        Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
        lambda: None,
    )
    world = _World()
    _tick(store, world, 4)
    assert len(store.active_recovery()) == 1
    store.clear_recovery("p", "T-1", "msg-1", "recovered_ok")
    s = _tick(store, world, 5)
    assert s.entries == []
    assert store.active_recovery() == []
    assert store.get("r1").state is PostState.UNCONFIRMED  # type: ignore[union-attr]
    assert world.posts == []


def test_repair_does_not_observe_keys_that_already_have_a_row(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    advance(store, "r1", Observation(tick=1, head="msg-1", eligible=True), lambda: None)
    advance(
        store,
        "r1",
        Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
        lambda: None,
    )
    world = _World()
    _tick(store, world, 4)
    assert len(store.active_recovery()) == 1
    calls: list[str] = []

    def failing_observe(res: Reservation, tick: int) -> Observation:
        calls.append(res.reservation_id)
        raise RuntimeError("observer down")

    for clear in (False, True):
        if clear:
            store.clear_recovery("p", "T-1", "msg-1", "recovered_ok")
        s = run_tick(store, True, failing_observe, world.post_for, 5, drive_type=_local)
        assert calls == []
        assert s.result == "ok"
        assert s.entries == []


def test_repair_observes_a_shared_key_once_per_pass(tmp_path: Path) -> None:
    store = _store(tmp_path, _res("r1"), _res("r2"))
    for rid in ("r1", "r2"):
        advance(store, rid, Observation(tick=1, head="msg-1", eligible=True), lambda: None)
        advance(
            store,
            rid,
            Observation(tick=3, head="msg-1", eligible=True, lookup=Lookup.NOT_FOUND),
            lambda: None,
        )
    world = _World()
    calls: list[str] = []

    def observe_once(res: Reservation, tick: int) -> Observation:
        calls.append(res.reservation_id)
        if len(calls) > 1:
            raise RuntimeError("redundant observation")
        return world.observe(res, tick)

    s = run_tick(store, True, observe_once, world.post_for, 4, drive_type=_local)
    assert len(calls) == 1
    assert s.result == "ok"
    assert len(store.active_recovery()) == 1


# --- off ---------------------------------------------------------------------------


def test_off_without_db_creates_no_file(tmp_path: Path) -> None:
    store = ReservationStore(tmp_path / DB_FILENAME)
    s = run_tick(store, False, None, None, None, drive_type=_local)
    assert s.counts == {} and s.result == "ok"
    assert not (tmp_path / DB_FILENAME).exists()


def test_off_with_db_changes_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path, _res())
    world = _World()
    before = _rows(store)
    for now in (1, 2, 3):
        s = run_tick(store, False, world.observe, world.post_for, now, drive_type=_local)
    assert s.counts == {"reserved": 1}
    assert world.posts == []
    assert _rows(store) == before


def test_on_without_ports_is_not_wired(tmp_path: Path) -> None:
    with pytest.raises(NotWired):
        run_tick(
            ReservationStore(tmp_path / DB_FILENAME), True, None, None, None, drive_type=_local
        )


# --- CLI boundary (Obj-34-3) ---------------------------------------------------------


def test_cli_off_without_db_prints_zero_counts(tmp_path: Path) -> None:
    out = io.StringIO()
    assert (
        main(["--state-dir", str(tmp_path), "--prompt-version", "3"], drive_type=_local, out=out)
        == 0
    )
    got = json.loads(out.getvalue())
    assert got == {
        "counts": {},
        "enabled": False,
        "entries": [],
        "error_class": None,
        "result": "ok",
    }
    assert not (tmp_path / DB_FILENAME).exists()


@pytest.mark.parametrize("with_db", [False, True])
def test_cli_prompt_version_5_is_not_wired(tmp_path: Path, with_db: bool) -> None:
    store = _store(tmp_path, _res()) if with_db else None
    before = _rows(store) if store else None
    out = io.StringIO()
    assert (
        main(["--state-dir", str(tmp_path), "--prompt-version", "5"], drive_type=_local, out=out)
        == 2
    )
    got = json.loads(out.getvalue())
    assert (got["result"], got["error_class"]) == ("error", "NotWired")
    if store is None:
        assert not (tmp_path / DB_FILENAME).exists()
    else:
        assert _rows(store) == before


# --- path refusal ------------------------------------------------------------------


def test_unc_path_is_refused() -> None:
    with pytest.raises(NetworkPathError):
        refuse_network_path(Path("\\\\server\\share\\refer-back.sqlite3"), _local)


def test_absent_file_under_a_remote_alias_is_checked_at_its_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file does not exist; the check still uses the resolved (link-followed) path."""
    target = tmp_path / "alias" / DB_FILENAME
    assert not target.exists()
    real_resolve = Path.resolve

    def fake_resolve(self: Path, strict: bool = False) -> Path:
        if self == target:
            return Path("\\\\server\\share\\" + DB_FILENAME)
        return real_resolve(self, strict=strict)

    monkeypatch.setattr(Path, "resolve", fake_resolve)
    with pytest.raises(NetworkPathError):
        refuse_network_path(target, _local)


def test_remote_drive_is_refused(tmp_path: Path) -> None:
    seen: list[str] = []

    def remote(root: str) -> int:
        seen.append(root)
        return DRIVE_REMOTE

    target = tmp_path / DB_FILENAME
    if not target.absolute().drive:
        pytest.skip("drive letters exist only on Windows")
    with pytest.raises(NetworkPathError):
        refuse_network_path(target, remote)
    assert seen
    out = io.StringIO()
    assert main(["--state-dir", str(tmp_path)], drive_type=remote, out=out) == 1
    assert json.loads(out.getvalue())["error_class"] == "NetworkPathError"
