"""PR-G attempt control (rev.3 G-1'', rev.4, rev.5 O-1/O-2/Obj-38-7; msg-14491, msg-14494,
msg-14496). Thread: T-decision-composer-prompt-v4-question-etiquette."""

from __future__ import annotations

import json
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path

from spirrow_mindwire.decision_request.attempt_session import (
    EXIT_ATTEMPT_PENDING,
    CardEffect,
    ReferBackEffect,
    begin,
    exit_for,
    finish,
)
from spirrow_mindwire.decision_request.compose_attempts import (
    AttemptState,
    ComposeProgress,
    NextStep,
)
from spirrow_mindwire.decision_request.recovery_contract import ComposeFailedDetail
from spirrow_mindwire.decision_request.refer_back import Reservation
from spirrow_mindwire.decision_request.refer_back_store import (
    RecoveryRecord,
    ReservationStore,
    read_body_conn,
    read_progress_conn,
)

KEY = ("p", "T-1", "msg-1")
T0 = datetime(2026, 12, 27, 0, 0, tzinfo=UTC)
CAP = timedelta(seconds=60)


def _store(tmp_path: Path) -> ReservationStore:
    return ReservationStore(tmp_path / "rb.sqlite3")


def _progress(store: ReservationStore) -> tuple[ComposeProgress, str | None]:
    conn = store.connect()
    try:
        raw = read_progress_conn(conn, KEY)
    finally:
        conn.close()
    assert raw is not None
    return ComposeProgress.from_dict(json.loads(raw[0])), raw[1]


def _rb(rid: str = "r1") -> ReferBackEffect:
    res = Reservation(
        reservation_id=rid, origin_head="msg-1", created_tick=0, project="p", thread_id="T-1"
    )
    return ReferBackEffect(res, "means_only", "msg-0", "model reason")


def _reservations(store: ReservationStore) -> int:
    conn = store.connect()
    try:
        return int(conn.execute("SELECT COUNT(*) FROM reservations").fetchone()[0])
    finally:
        conn.close()


def test_start_commits_running_row_with_capped_deadline(tmp_path: Path) -> None:
    store = _store(tmp_path)
    b = begin(store, KEY, now=T0, deadline_cap=CAP)
    assert b.step is NextStep.START and b.attempt_token
    cur = _progress(store)[0].current
    assert cur is not None and cur.state is AttemptState.RUNNING
    assert cur.deadline_at == T0 + CAP  # min(15-minute default, 60 s cap)


def test_crash_before_result_commit_keeps_running_row_then_one_failure(tmp_path: Path) -> None:
    """Obj-36-1 min: the started row survives unchanged; a later expiry counts once."""
    store = _store(tmp_path)
    b = begin(store, KEY, now=T0, deadline_cap=CAP)
    before = _progress(store)[0]
    # The result transaction never commits (crash): nothing of it is written.
    assert _progress(store)[0] == before and _reservations(store) == 0
    b2 = begin(store, KEY, now=T0 + CAP, deadline_cap=CAP)
    assert b2.step is NextStep.START and b2.attempt_token != b.attempt_token
    attempts = _progress(store)[0].attempts
    assert [a.state for a in attempts] == [AttemptState.FAILED, AttemptState.RUNNING]
    assert attempts[0].fail_detail is ComposeFailedDetail.TIMEOUT
    assert attempts[0].attempt_token == before.attempts[0].attempt_token
    assert attempts[0].deadline_at == before.attempts[0].deadline_at


def test_wait_before_the_deadline(tmp_path: Path) -> None:
    store = _store(tmp_path)
    begin(store, KEY, now=T0, deadline_cap=CAP)
    b = begin(store, KEY, now=T0 + CAP / 2, deadline_cap=CAP)
    assert b.step is NextStep.WAIT and exit_for(b.step, None) == EXIT_ATTEMPT_PENDING


def test_late_result_has_no_effect_and_counts_one_failure(tmp_path: Path) -> None:
    """Obj-38-1 / Obj-36-2: a referral and a card arriving at 70 s on a 60 s deadline."""
    for effect in (_rb(), CardEffect()):
        store = _store(tmp_path / type(effect).__name__)
        (tmp_path / type(effect).__name__).mkdir()
        store.ensure_recovery(RecoveryRecord(*KEY, "compose_failed", "validation"))
        b = begin(store, KEY, now=T0, deadline_cap=CAP)
        assert b.attempt_token is not None
        f = finish(
            store,
            KEY,
            attempt_token=b.attempt_token,
            now=T0 + timedelta(seconds=70),
            fail_detail=None,
            envelope_json='{"ok": 1}',
            effect=effect,
        )
        assert not f.accepted and f.envelope_json is None
        assert exit_for(f.step, f.envelope_json) == EXIT_ATTEMPT_PENDING
        _, saved = _progress(store)
        assert saved is None and _reservations(store) == 0
        assert len(store.active_recovery()) == 1  # not cleared
        # The following expiry changes nothing: exactly one failure.
        begin(store, KEY, now=T0 + timedelta(seconds=71), deadline_cap=CAP)
        failed = [a for a in _progress(store)[0].attempts if a.state is AttemptState.FAILED]
        assert len(failed) == 1 and failed[0].fail_detail is ComposeFailedDetail.TIMEOUT


def test_stale_token_changes_nothing(tmp_path: Path) -> None:
    store = _store(tmp_path)
    begin(store, KEY, now=T0, deadline_cap=CAP)
    before = _progress(store)
    f = finish(
        store,
        KEY,
        attempt_token="not-it",
        now=T0,
        fail_detail=None,
        envelope_json="{}",
        effect=_rb(),
    )
    assert not f.accepted and _progress(store) == before and _reservations(store) == 0


def test_accepted_failure_has_no_effect(tmp_path: Path) -> None:
    """Obj-38-2: three accepted author_ineligible results -> 3, 3, then 0 with one record."""
    store = _store(tmp_path)
    exits = []
    for i in range(3):
        now = T0 + timedelta(minutes=10 * i)
        b = begin(store, KEY, now=now, deadline_cap=CAP)
        assert b.step is NextStep.START and b.attempt_token is not None
        f = finish(
            store,
            KEY,
            attempt_token=b.attempt_token,
            now=now,
            fail_detail=ComposeFailedDetail.AUTHOR_INELIGIBLE,
            envelope_json="{}",
            effect=_rb(f"r{i}"),
        )
        assert f.accepted and f.envelope_json is None
        exits.append(exit_for(f.step, f.envelope_json))
    assert exits == [EXIT_ATTEMPT_PENDING, EXIT_ATTEMPT_PENDING, 0]
    assert _reservations(store) == 0
    recs = store.active_recovery()
    assert [(r.recovery_class, r.recovery_detail) for r in recs] == [
        ("compose_failed", "author_ineligible")
    ]
    # Obj-38-7: recorded by the third run itself; a fourth run is COMPOSE_FAILED, idempotent.
    assert begin(store, KEY, now=T0 + timedelta(hours=1), deadline_cap=CAP).step is (
        NextStep.COMPOSE_FAILED
    )
    assert len(store.active_recovery()) == 1


def test_card_success_clears_recovery_and_replays_after_crash(tmp_path: Path) -> None:
    """Obj-38-3 / Obj-39-3 (card): same card returned, no reservation, cleared once."""
    store = _store(tmp_path)
    store.ensure_recovery(RecoveryRecord(*KEY, "compose_failed", "validation"))
    b = begin(store, KEY, now=T0, deadline_cap=CAP)
    assert b.attempt_token is not None
    f = finish(
        store,
        KEY,
        attempt_token=b.attempt_token,
        now=T0,
        fail_detail=None,
        envelope_json='{"card": 1}',
        effect=CardEffect(),
    )
    assert f.accepted and exit_for(f.step, f.envelope_json) == 0
    # Crash before output: the next run replays, composes nothing, repeats no effect.
    r = begin(store, KEY, now=T0 + timedelta(hours=1), deadline_cap=CAP)
    assert r.step is NextStep.DONE and r.replay_envelope == '{"card": 1}'
    assert exit_for(r.step, r.replay_envelope) == 0
    assert _reservations(store) == 0 and store.active_recovery() == []
    assert len(_progress(store)[0].attempts) == 1


def test_refer_back_success_writes_one_reservation_and_body_and_replays(tmp_path: Path) -> None:
    """Obj-39-3 (refer-back): one reservation and one text row, not repeated on replay."""
    store = _store(tmp_path)
    b = begin(store, KEY, now=T0, deadline_cap=CAP)
    assert b.attempt_token is not None
    finish(
        store,
        KEY,
        attempt_token=b.attempt_token,
        now=T0,
        fail_detail=None,
        envelope_json='{"referred": 1}',
        effect=_rb(),
    )
    for _ in range(2):
        r = begin(store, KEY, now=T0 + timedelta(hours=1), deadline_cap=CAP)
        assert r.replay_envelope == '{"referred": 1}'
    assert _reservations(store) == 1
    conn = store.connect()
    try:
        assert read_body_conn(conn, "r1") == ("means_only", "msg-0", "model reason")
        assert conn.execute("SELECT COUNT(*) FROM refer_back_bodies").fetchone()[0] == 1
    finally:
        conn.close()


def test_failed_effect_rolls_back_the_progress_too(tmp_path: Path) -> None:
    """One commit: a reservation id collision aborts the result, the running row stays."""
    store = _store(tmp_path)
    store.create(_rb().reservation)
    b = begin(store, KEY, now=T0, deadline_cap=CAP)
    assert b.attempt_token is not None
    before = _progress(store)
    try:
        finish(
            store,
            KEY,
            attempt_token=b.attempt_token,
            now=T0,
            fail_detail=None,
            envelope_json="{}",
            effect=_rb(),
        )
    except sqlite3.IntegrityError:
        pass
    else:  # pragma: no cover
        raise AssertionError("expected the duplicate reservation to fail")
    assert _progress(store) == before


def test_exit_rule() -> None:
    assert exit_for(NextStep.DONE, "{}") == 0
    assert exit_for(NextStep.COMPOSE_FAILED, None) == 0
    assert exit_for(NextStep.DONE, None) == EXIT_ATTEMPT_PENDING
    assert exit_for(NextStep.START, None) == EXIT_ATTEMPT_PENDING
    assert exit_for(NextStep.WAIT, None) == EXIT_ATTEMPT_PENDING
