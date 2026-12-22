"""Per-request composer attempts: at most three, each with its own deadline.

Thread T-decision-composer-prompt-v4-question-etiquette, design rev.7 §0 (msg-12884),
which carries out Takahito's ruling A (msg-12880): every composer attempt has its own
deadline; an expired attempt counts as one failure; a result that comes back after its
attempt's deadline is thrown away (never resolves the request twice); only when all
three attempts have failed does the request become a ``compose_failed`` recovery item.

This module is pure: it holds the ``compose-progress`` record for one request and the
transitions on it. It does not run the composer, kill a subprocess, read a clock or
write a file -- the caller passes ``now`` in and persists what comes back (as JSON,
:meth:`ComposeProgress.to_dict` / :meth:`ComposeProgress.from_dict`). Every value is a
frozen dataclass; a transition returns a new record.

Outcomes of one attempt:

* ``done`` -- the attempt ended in ``ok`` (a card) or in a refer-back that can actually
  be posted. These are the only two ways a request ends before its third attempt.
* ``failed`` with one :class:`ComposeFailedDetail`: ``validation``, one of the four
  refer-back ineligibility reasons, ``timeout`` or ``interrupted``.

The rules below each name the test that pins them.
"""

from __future__ import annotations

import math
import secrets
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from spirrow_mindwire.decision_request.recovery_contract import ComposeFailedDetail

MAX_ATTEMPTS = 3
"""Attempts per request before ``compose_failed`` (msg-12847 condition 2, rev.7 §0)."""

DEFAULT_ATTEMPT_DEADLINE = timedelta(minutes=15)
"""The starting deadline when no run-time measurement exists (msg-12880, rev.7 §0)."""

P95_MULTIPLIER = 2
"""The deadline is twice the measured p95 run time (msg-12880, rev.7 §0)."""

LATE_RESULT_DISCARDED = "late_result_discarded"
"""The log word for a result that was not taken (rev.7 §0)."""


class AttemptState(StrEnum):
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"


class ComposeAttemptError(ValueError):
    """A transition was asked for that the current record does not allow."""


@dataclass(frozen=True)
class Attempt:
    """One composer attempt of one request."""

    attempt_no: int
    attempt_token: str
    started_at: datetime
    deadline_at: datetime
    state: AttemptState
    ended_at: datetime | None = None
    fail_detail: ComposeFailedDetail | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt_no": self.attempt_no,
            "attempt_token": self.attempt_token,
            "started_at": self.started_at.isoformat(),
            "deadline_at": self.deadline_at.isoformat(),
            "state": self.state.value,
            "ended_at": self.ended_at.isoformat() if self.ended_at else None,
            "fail_detail": self.fail_detail.value if self.fail_detail else None,
        }

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> Attempt:
        state = AttemptState(raw["state"])
        detail = raw.get("fail_detail")
        ended = raw.get("ended_at")
        attempt = cls(
            attempt_no=int(raw["attempt_no"]),
            attempt_token=str(raw["attempt_token"]),
            started_at=datetime.fromisoformat(raw["started_at"]),
            deadline_at=datetime.fromisoformat(raw["deadline_at"]),
            state=state,
            ended_at=datetime.fromisoformat(ended) if ended else None,
            fail_detail=ComposeFailedDetail(detail) if detail else None,
        )
        if (state is AttemptState.FAILED) != (attempt.fail_detail is not None):
            raise ComposeAttemptError("fail_detail is set exactly when state is failed")
        if not 1 <= attempt.attempt_no <= MAX_ATTEMPTS:
            raise ComposeAttemptError(f"attempt_no out of range: {attempt.attempt_no}")
        return attempt


class NextStep(StrEnum):
    """What the caller does next for a request (see :func:`next_step`)."""

    START = "start"
    """No attempt is running and fewer than three have failed: start one."""

    WAIT = "wait"
    """An attempt is running inside its deadline."""

    DONE = "done"
    """An attempt ended in ``ok`` or a postable refer-back."""

    COMPOSE_FAILED = "compose_failed"
    """Three attempts failed; record ``compose_failed`` with :func:`final_fail_detail`."""


@dataclass(frozen=True)
class ComposeProgress:
    """The ``compose-progress`` record of one request: its attempts, oldest first."""

    attempts: tuple[Attempt, ...] = ()

    @property
    def current(self) -> Attempt | None:
        return self.attempts[-1] if self.attempts else None

    def to_dict(self) -> dict[str, Any]:
        return {"attempts": [a.to_dict() for a in self.attempts]}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ComposeProgress:
        attempts = tuple(Attempt.from_dict(a) for a in raw.get("attempts", ()))
        for i, a in enumerate(attempts, start=1):
            if a.attempt_no != i:
                raise ComposeAttemptError("attempt_no must run 1, 2, 3 in order")
        for a in attempts[:-1]:
            if a.state is not AttemptState.FAILED:
                raise ComposeAttemptError("only the last attempt may be running or done")
        # A result is matched to its attempt by token alone, so two attempts sharing one
        # would let an expired attempt's late result resolve the running one (PR #721
        # gate round 1, Obj-1-5). Pinned by
        # tests/test_compose_attempts.py::test_restored_progress_with_duplicate_tokens_is_refused.
        tokens = [a.attempt_token for a in attempts]
        if any(not t for t in tokens) or len(set(tokens)) != len(tokens):
            raise ComposeAttemptError("attempt tokens must be non-empty and distinct")
        return cls(attempts)


def _replace_current(progress: ComposeProgress, attempt: Attempt) -> ComposeProgress:
    return ComposeProgress((*progress.attempts[:-1], attempt))


def next_step(progress: ComposeProgress) -> NextStep:
    """Decide what happens next. A running attempt past its deadline is not ``WAIT``:
    call :func:`expire` first (the caller's tick does that before asking).

    Pinned by tests/test_compose_attempts.py::test_next_step_covers_every_state.
    """
    cur = progress.current
    if cur is None:
        return NextStep.START
    if cur.state is AttemptState.DONE:
        return NextStep.DONE
    if cur.state is AttemptState.RUNNING:
        return NextStep.WAIT
    return NextStep.START if cur.attempt_no < MAX_ATTEMPTS else NextStep.COMPOSE_FAILED


def final_fail_detail(progress: ComposeProgress) -> ComposeFailedDetail:
    """The ``compose_failed`` detail: the reason the LAST attempt failed (rev.9 §3 B37)."""
    if next_step(progress) is not NextStep.COMPOSE_FAILED:
        raise ComposeAttemptError("the request has not failed all its attempts")
    cur = progress.current
    assert cur is not None and cur.fail_detail is not None
    return cur.fail_detail


def start_attempt(
    progress: ComposeProgress,
    *,
    now: datetime,
    deadline: timedelta = DEFAULT_ATTEMPT_DEADLINE,
    token_factory: Callable[[], str] = lambda: secrets.token_hex(16),
) -> ComposeProgress:
    """Begin the next attempt with a fresh random ``attempt_token``.

    Refused unless :func:`next_step` is ``START``: never a fourth attempt, never two
    running at once, never after ``done``. Pinned by
    tests/test_compose_attempts.py::test_start_refused_unless_next_step_is_start.

    The new token is refused when it is empty or equals an earlier attempt's token
    (PR #721 gate round 1, Obj-1-5; pinned by
    tests/test_compose_attempts.py::test_start_refuses_a_reused_token). A ``deadline``
    whose ``now + deadline`` cannot be represented falls back to
    :data:`DEFAULT_ATTEMPT_DEADLINE` (PR #721 gate round 1, Obj-1-6; pinned by
    tests/test_compose_attempts.py::test_representable_but_overflowing_deadline_falls_back).
    """
    if next_step(progress) is not NextStep.START:
        raise ComposeAttemptError(f"cannot start an attempt at {next_step(progress)}")
    if deadline <= timedelta(0):
        raise ComposeAttemptError("deadline must be positive")
    token = token_factory()
    if not token or token in {a.attempt_token for a in progress.attempts}:
        raise ComposeAttemptError("attempt token must be non-empty and not reused")
    try:
        deadline_at = now + deadline
    except OverflowError:
        deadline_at = now + DEFAULT_ATTEMPT_DEADLINE
    attempt = Attempt(
        attempt_no=len(progress.attempts) + 1,
        attempt_token=token,
        started_at=now,
        deadline_at=deadline_at,
        state=AttemptState.RUNNING,
    )
    return ComposeProgress((*progress.attempts, attempt))


@dataclass(frozen=True)
class ResultVerdict:
    """What :func:`record_result` decided about a returned composer result."""

    progress: ComposeProgress
    accepted: bool
    log_word: str | None = None
    """``late_result_discarded`` when the result was not taken."""


def record_result(
    progress: ComposeProgress,
    *,
    attempt_token: str,
    now: datetime,
    fail_detail: ComposeFailedDetail | None = None,
) -> ResultVerdict:
    """Record what one attempt returned: success (``fail_detail=None``) or a failure
    the result itself shows (``validation`` or a refer-back ineligibility reason).

    The result is taken only when ``attempt_token`` is the current attempt's token,
    that attempt is ``running``, and ``now`` is before its ``deadline_at``. Otherwise
    nothing about the result is used and the verdict carries
    ``late_result_discarded``; if the current attempt was still running but past its
    deadline, it becomes ``failed/timeout`` at the same time. Pinned by
    tests/test_compose_attempts.py::test_late_result_is_discarded_and_times_out and
    tests/test_compose_attempts.py::test_result_with_stale_token_changes_nothing.
    """
    if fail_detail in (ComposeFailedDetail.TIMEOUT, ComposeFailedDetail.INTERRUPTED):
        raise ComposeAttemptError("timeout/interrupted are not results; use expire/recover")
    cur = progress.current
    if cur is None or cur.attempt_token != attempt_token or cur.state is not AttemptState.RUNNING:
        return ResultVerdict(progress, accepted=False, log_word=LATE_RESULT_DISCARDED)
    if now >= cur.deadline_at:
        return ResultVerdict(
            expire(progress, now=now), accepted=False, log_word=LATE_RESULT_DISCARDED
        )
    ended = replace(
        cur,
        state=AttemptState.FAILED if fail_detail else AttemptState.DONE,
        ended_at=now,
        fail_detail=fail_detail,
    )
    return ResultVerdict(_replace_current(progress, ended), accepted=True)


def expire(progress: ComposeProgress, *, now: datetime) -> ComposeProgress:
    """Turn a running attempt whose deadline has passed into ``failed/timeout``.

    No change when nothing is running or the deadline is still ahead. This holds
    whether or not the composer subprocess could be stopped. Pinned by
    tests/test_compose_attempts.py::test_expire_only_at_or_after_deadline.
    """
    cur = progress.current
    if cur is None or cur.state is not AttemptState.RUNNING or now < cur.deadline_at:
        return progress
    timed_out = replace(
        cur, state=AttemptState.FAILED, ended_at=now, fail_detail=ComposeFailedDetail.TIMEOUT
    )
    return _replace_current(progress, timed_out)


def recover_after_restart(
    progress: ComposeProgress, *, now: datetime, process_alive: bool | None
) -> ComposeProgress:
    """Settle a running attempt found when the wrapper starts again (rev.7 §0, B29).

    * ``process_alive=False`` -- the process is known gone: ``failed/interrupted``.
    * ``process_alive=None`` -- not known: wait for ``deadline_at``, then ``timeout``.
    * ``process_alive=True`` -- still running: leave it to its deadline.

    Pinned by tests/test_compose_attempts.py::test_recover_after_restart.
    """
    cur = progress.current
    if cur is None or cur.state is not AttemptState.RUNNING:
        return progress
    if process_alive is False:
        interrupted = replace(
            cur,
            state=AttemptState.FAILED,
            ended_at=now,
            fail_detail=ComposeFailedDetail.INTERRUPTED,
        )
        return _replace_current(progress, interrupted)
    return expire(progress, now=now)


def deadline_from_durations(durations_seconds: Iterable[float]) -> timedelta:
    """The per-attempt deadline: ``P95_MULTIPLIER`` times the p95 of measured run times,
    or :data:`DEFAULT_ATTEMPT_DEADLINE` when there is no measurement.

    p95 is nearest-rank (the ceil(0.95 * n)-th smallest). Only finite, positive
    measurements count (a zero from rounded telemetry, a negative, NaN or infinity is
    dropped), and a result that is not a positive, representable timedelta falls back to
    the default (PR #720 gate round 1, Obj-1-8). A representable duration can still
    overflow once added to a start time; :func:`start_attempt` guards that (PR #721 gate
    round 1, Obj-1-6). Pinned by tests/test_compose_attempts.py::test_deadline_from_durations
    and tests/test_compose_attempts.py::test_deadline_ignores_unusable_measurements.
    """
    values = sorted(
        float(d)
        for d in durations_seconds
        if d is not None and math.isfinite(float(d)) and float(d) > 0
    )
    if not values:
        return DEFAULT_ATTEMPT_DEADLINE
    rank = math.ceil(0.95 * len(values))
    try:
        deadline = timedelta(seconds=P95_MULTIPLIER * values[rank - 1])
    except OverflowError:
        return DEFAULT_ATTEMPT_DEADLINE
    return deadline if deadline > timedelta(0) else DEFAULT_ATTEMPT_DEADLINE


__all__ = [
    "DEFAULT_ATTEMPT_DEADLINE",
    "LATE_RESULT_DISCARDED",
    "MAX_ATTEMPTS",
    "P95_MULTIPLIER",
    "Attempt",
    "AttemptState",
    "ComposeAttemptError",
    "ComposeProgress",
    "NextStep",
    "ResultVerdict",
    "deadline_from_durations",
    "expire",
    "final_fail_detail",
    "next_step",
    "record_result",
    "recover_after_restart",
    "start_attempt",
]
