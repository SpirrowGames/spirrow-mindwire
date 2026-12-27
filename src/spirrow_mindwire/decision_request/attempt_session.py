"""Attempt control over the refer-back SQLite: the composer CLI's two transactions.

PR-G of T-decision-composer-prompt-v4-question-etiquette (design rev.3 G-1'' msg-14491,
rev.4 (a)/(b)/(d)/(e) msg-14494, rev.5 O-1/O-2/O-4 msg-14496). Each CLI run is at most
one attempt of one request; the request key is (project, thread_id, last_msg_id), the
same key as a recovery record.

* :func:`begin` (transaction 1) re-reads the progress row, runs ``expire`` and
  ``next_step``, and commits a new ``running`` attempt before the composer is called.
* :func:`finish` (transaction 2) re-reads the row, runs ``record_result`` unchanged,
  always writes ``verdict.progress`` back, and writes the route's effect (reservation and
  text row, or ``clear_recovery("recovered_ok")``) plus the envelope to replay only when
  the result was accepted as a success -- all in one commit.
* Either transaction that reaches ``COMPOSE_FAILED`` writes the ``compose_failed``
  recovery itself (Einstein round 38, Obj-38-7).

The attempt rules themselves stay in :mod:`compose_attempts`; nothing here re-decides
them. The exit-code rule of O-1 is :func:`exit_for`.
"""

from __future__ import annotations

import json
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from spirrow_mindwire.decision_request.compose_attempts import (
    AttemptState,
    ComposeProgress,
    NextStep,
    deadline_from_durations,
    expire,
    final_fail_detail,
    next_step,
    record_result,
    start_attempt,
)
from spirrow_mindwire.decision_request.recovery_contract import (
    ComposeFailedDetail,
    RecoveryClass,
)
from spirrow_mindwire.decision_request.refer_back import Reservation
from spirrow_mindwire.decision_request.refer_back_store import (
    RecoveryRecord,
    ReservationStore,
    clear_recovery_conn,
    create_conn,
    ensure_recovery_conn,
    insert_body_conn,
    read_progress_conn,
    write_progress_conn,
)

RequestKey = tuple[str, str, str]
"""(project, thread_id, last_msg_id)."""

EXIT_ATTEMPT_PENDING = 3
"""O-1: no stdout, so the wrapper caches nothing and a later run is the next attempt."""


@dataclass(frozen=True)
class ReferBackEffect:
    """The route effect of an accepted postable refer-back: one reservation and its text row."""

    reservation: Reservation
    kind: str
    goal_msg_id: str | None
    reason: str


@dataclass(frozen=True)
class CardEffect:
    """The route effect of an accepted card: the same key's recovery is cleared (G-5)."""


RouteEffect = ReferBackEffect | CardEffect


@dataclass(frozen=True)
class Begun:
    """What transaction 1 committed."""

    step: NextStep
    attempt_token: str | None = None
    """Set only for ``START``: the token :func:`finish` must present."""
    replay_envelope: str | None = None
    """Set only for ``DONE``: the envelope transaction 2 saved (O-2)."""


@dataclass(frozen=True)
class Finished:
    """What transaction 2 committed."""

    step: NextStep
    accepted: bool
    envelope_json: str | None
    """The accepted success envelope, or None."""


def _load(raw: tuple[str, str | None] | None) -> tuple[ComposeProgress, str | None]:
    if raw is None:
        return ComposeProgress(), None
    return ComposeProgress.from_dict(json.loads(raw[0])), raw[1]


def _dump(progress: ComposeProgress) -> str:
    return json.dumps(progress.to_dict(), sort_keys=True)


def _done_durations(conn: sqlite3.Connection) -> list[float]:
    rows = conn.execute("SELECT progress_json FROM compose_progress").fetchall()
    out: list[float] = []
    for (raw,) in rows:
        for a in ComposeProgress.from_dict(json.loads(raw)).attempts:
            if a.state is AttemptState.DONE and a.ended_at is not None:
                out.append((a.ended_at - a.started_at).total_seconds())
    return out


def _record_if_failed(
    conn: sqlite3.Connection, key: RequestKey, progress: ComposeProgress
) -> NextStep:
    step = next_step(progress)
    if step is NextStep.COMPOSE_FAILED:
        ensure_recovery_conn(
            conn,
            RecoveryRecord(
                *key,
                recovery_class=RecoveryClass.COMPOSE_FAILED.value,
                recovery_detail=final_fail_detail(progress).value,
            ),
        )
    return step


def begin(
    store: ReservationStore,
    key: RequestKey,
    *,
    now: datetime,
    deadline_cap: timedelta,
    token_factory: Callable[[], str] = lambda: secrets.token_hex(16),
) -> Begun:
    """Transaction 1. ``deadline_at`` is now + min(2 x p95 of past ``done`` attempts, or the
    15-minute default, ``deadline_cap``) (rev.4 (d)). Pinned by
    ``tests/test_attempt_session.py::test_start_commits_running_row_with_capped_deadline``.
    """
    conn = store.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            progress, saved = _load(read_progress_conn(conn, key))
            progress = expire(progress, now=now)
            step = _record_if_failed(conn, key, progress)
            token: str | None = None
            if step is NextStep.START:
                deadline = min(deadline_from_durations(_done_durations(conn)), deadline_cap)
                progress = start_attempt(
                    progress, now=now, deadline=deadline, token_factory=token_factory
                )
                cur = progress.current
                assert cur is not None
                token = cur.attempt_token
            write_progress_conn(conn, key, _dump(progress))
            conn.execute("COMMIT")
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()
    return Begun(
        step=step,
        attempt_token=token,
        replay_envelope=saved if step is NextStep.DONE else None,
    )


def finish(
    store: ReservationStore,
    key: RequestKey,
    *,
    attempt_token: str,
    now: datetime,
    fail_detail: ComposeFailedDetail | None,
    envelope_json: str,
    effect: RouteEffect | None,
) -> Finished:
    """Transaction 2. ``effect`` and ``envelope_json`` are written only when
    ``record_result`` accepted the result as a success. Pinned by
    ``tests/test_attempt_session.py::test_late_result_has_no_effect_and_counts_one_failure``
    and ``tests/test_attempt_session.py::test_accepted_failure_has_no_effect``.
    """
    conn = store.connect()
    try:
        conn.execute("BEGIN IMMEDIATE")
        try:
            progress, _ = _load(read_progress_conn(conn, key))
            verdict = record_result(
                progress, attempt_token=attempt_token, now=now, fail_detail=fail_detail
            )
            success = verdict.accepted and fail_detail is None
            saved: str | None = None
            if success:
                if isinstance(effect, ReferBackEffect):
                    create_conn(conn, effect.reservation)
                    insert_body_conn(
                        conn,
                        effect.reservation.reservation_id,
                        effect.kind,
                        effect.goal_msg_id,
                        effect.reason,
                    )
                elif isinstance(effect, CardEffect):
                    clear_recovery_conn(conn, *key, "recovered_ok")
                saved = envelope_json
            write_progress_conn(conn, key, _dump(verdict.progress), saved)
            step = _record_if_failed(conn, key, verdict.progress)
            conn.execute("COMMIT")
        except BaseException:
            conn.rollback()
            raise
    finally:
        conn.close()
    return Finished(step=step, accepted=verdict.accepted, envelope_json=saved)


def exit_for(step: NextStep, envelope_json: str | None) -> int:
    """O-1: 0 for an accepted ``DONE`` (or its replay) and for ``COMPOSE_FAILED``;
    :data:`EXIT_ATTEMPT_PENDING` for everything else. Pinned by
    ``tests/test_attempt_session.py::test_exit_rule``."""
    if step is NextStep.DONE and envelope_json is not None:
        return 0
    if step is NextStep.COMPOSE_FAILED:
        return 0
    return EXIT_ATTEMPT_PENDING


__all__ = [
    "EXIT_ATTEMPT_PENDING",
    "Begun",
    "CardEffect",
    "Finished",
    "ReferBackEffect",
    "RequestKey",
    "RouteEffect",
    "begin",
    "exit_for",
    "finish",
]
