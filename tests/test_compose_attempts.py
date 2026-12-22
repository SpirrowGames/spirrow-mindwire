"""Composer attempts: three at most, each with a deadline; late results are discarded.

Thread T-decision-composer-prompt-v4-question-etiquette, rev.7 §0 (msg-12884), ruling A
(msg-12880). Sequences named in rev.7 §7 are covered at the level of this pure module.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

import pytest

from spirrow_mindwire.decision_request.compose_attempts import (
    DEFAULT_ATTEMPT_DEADLINE,
    LATE_RESULT_DISCARDED,
    Attempt,
    AttemptState,
    ComposeAttemptError,
    ComposeProgress,
    NextStep,
    deadline_from_durations,
    expire,
    final_fail_detail,
    next_step,
    record_result,
    recover_after_restart,
    start_attempt,
)
from spirrow_mindwire.decision_request.recovery_contract import ComposeFailedDetail as D

T0 = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
DL = timedelta(minutes=10)


def _tokens() -> Callable[[], str]:
    counter = itertools.count(1)
    return lambda: f"tok-{next(counter)}"


def _start(
    p: ComposeProgress, now: datetime = T0, tf: Callable[[], str] | None = None
) -> ComposeProgress:
    return start_attempt(p, now=now, deadline=DL, token_factory=tf or _tokens())


def _cur(p: ComposeProgress) -> Attempt:
    assert p.current is not None
    return p.current


def test_next_step_covers_every_state() -> None:
    p = ComposeProgress()
    assert next_step(p) is NextStep.START
    tf = _tokens()
    p = _start(p, tf=tf)
    assert next_step(p) is NextStep.WAIT
    p = record_result(p, attempt_token="tok-1", now=T0, fail_detail=D.VALIDATION).progress
    assert next_step(p) is NextStep.START
    p = _start(p, tf=tf)
    p = record_result(p, attempt_token="tok-2", now=T0).progress
    assert next_step(p) is NextStep.DONE


def test_start_refused_unless_next_step_is_start() -> None:
    tf = _tokens()
    p = _start(ComposeProgress(), tf=tf)
    with pytest.raises(ComposeAttemptError):
        _start(p, tf=tf)  # one is running
    for i in (1, 2, 3):
        if i > 1:
            p = _start(p, tf=tf)
        p = record_result(p, attempt_token=f"tok-{i}", now=T0, fail_detail=D.VALIDATION).progress
    assert next_step(p) is NextStep.COMPOSE_FAILED
    with pytest.raises(ComposeAttemptError):
        _start(p, tf=tf)  # never a fourth
    done = record_result(_start(ComposeProgress()), attempt_token="tok-1", now=T0).progress
    with pytest.raises(ComposeAttemptError):
        _start(done)  # never after done


def test_each_attempt_gets_its_own_token_and_deadline() -> None:
    tf = _tokens()
    p = _start(ComposeProgress(), tf=tf)
    p = expire(p, now=T0 + DL)
    p = _start(p, now=T0 + DL, tf=tf)
    a1, a2 = p.attempts
    assert (a1.attempt_no, a2.attempt_no) == (1, 2)
    assert a1.attempt_token != a2.attempt_token
    assert a2.deadline_at == T0 + DL + DL


def test_expire_only_at_or_after_deadline() -> None:
    p = _start(ComposeProgress())
    assert expire(p, now=T0 + DL - timedelta(seconds=1)) == p
    timed = expire(p, now=T0 + DL)
    assert _cur(timed).state is AttemptState.FAILED
    assert _cur(timed).fail_detail is D.TIMEOUT
    assert expire(timed, now=T0 + 2 * DL) == timed


def test_late_result_is_discarded_and_times_out() -> None:
    # rev.7 §7: attempt 1 returns ok after its deadline -> timeout, result discarded,
    # attempt 2 ok -> the request resolves once, as a decision.
    tf = _tokens()
    p = _start(ComposeProgress(), tf=tf)
    v = record_result(p, attempt_token="tok-1", now=T0 + DL + timedelta(seconds=1))
    assert not v.accepted and v.log_word == LATE_RESULT_DISCARDED
    assert _cur(v.progress).fail_detail is D.TIMEOUT
    p = _start(v.progress, now=T0 + DL, tf=tf)
    v2 = record_result(p, attempt_token="tok-2", now=T0 + DL + timedelta(minutes=1))
    assert v2.accepted and next_step(v2.progress) is NextStep.DONE


def test_result_with_stale_token_changes_nothing() -> None:
    tf = _tokens()
    p = _start(ComposeProgress(), tf=tf)
    p = expire(p, now=T0 + DL)
    p = _start(p, now=T0 + DL, tf=tf)
    # attempt 1's result arrives while attempt 2 runs: not taken, attempt 2 untouched
    v = record_result(p, attempt_token="tok-1", now=T0 + DL + timedelta(seconds=5))
    assert not v.accepted and v.log_word == LATE_RESULT_DISCARDED
    assert v.progress == p
    # a second result for an already-ended attempt is not taken either
    done = record_result(p, attempt_token="tok-2", now=T0 + DL + timedelta(seconds=6)).progress
    again = record_result(done, attempt_token="tok-2", now=T0 + DL + timedelta(seconds=7))
    assert not again.accepted and again.progress == done


def test_three_timeouts_is_compose_failed_timeout() -> None:
    tf = _tokens()
    p = ComposeProgress()
    now = T0
    for _ in range(3):
        p = _start(p, now=now, tf=tf)
        now += DL
        p = expire(p, now=now)
    assert next_step(p) is NextStep.COMPOSE_FAILED
    assert final_fail_detail(p) is D.TIMEOUT


def test_final_detail_is_the_last_attempts_reason() -> None:
    tf = _tokens()
    p = ComposeProgress()
    for i, d in enumerate((D.VALIDATION, D.TIMEOUT, D.EMERGENCY_STOP), start=1):
        p = _start(p, tf=tf)
        if d is D.TIMEOUT:
            p = expire(p, now=T0 + DL)
        else:
            p = record_result(p, attempt_token=f"tok-{i}", now=T0, fail_detail=d).progress
    assert final_fail_detail(p) is D.EMERGENCY_STOP
    with pytest.raises(ComposeAttemptError):
        final_fail_detail(_start(ComposeProgress()))


def test_timeout_and_interrupted_are_not_results() -> None:
    p = _start(ComposeProgress())
    for d in (D.TIMEOUT, D.INTERRUPTED):
        with pytest.raises(ComposeAttemptError):
            record_result(p, attempt_token="tok-1", now=T0, fail_detail=d)


@pytest.mark.parametrize("stop_at", [1, 2, 3])
def test_recover_after_restart(stop_at: int) -> None:
    # rev.7 §7: attempt 1 fails validation, the process dies during a later attempt;
    # on restart the attempt is interrupted and the request moves on, never stays running.
    tf = _tokens()
    p = ComposeProgress()
    for i in range(1, stop_at):
        p = _start(p, tf=tf)
        p = record_result(p, attempt_token=f"tok-{i}", now=T0, fail_detail=D.VALIDATION).progress
    p = _start(p, tf=tf)

    gone = recover_after_restart(p, now=T0 + timedelta(minutes=1), process_alive=False)
    assert _cur(gone).fail_detail is D.INTERRUPTED
    expected = NextStep.COMPOSE_FAILED if stop_at == 3 else NextStep.START
    assert next_step(gone) is expected

    unknown_early = recover_after_restart(p, now=T0 + timedelta(minutes=1), process_alive=None)
    assert unknown_early == p  # wait for the deadline
    unknown_late = recover_after_restart(p, now=T0 + DL, process_alive=None)
    assert _cur(unknown_late).fail_detail is D.TIMEOUT

    alive = recover_after_restart(p, now=T0 + timedelta(minutes=1), process_alive=True)
    assert alive == p


def test_round_trip_and_strict_load() -> None:
    tf = _tokens()
    p = _start(ComposeProgress(), tf=tf)
    p = expire(p, now=T0 + DL)
    p = _start(p, now=T0 + DL, tf=tf)
    assert ComposeProgress.from_dict(p.to_dict()) == p

    raw = p.to_dict()
    raw["attempts"][0]["state"] = "running"
    with pytest.raises(ComposeAttemptError):
        ComposeProgress.from_dict(raw)  # an earlier attempt still running
    raw = p.to_dict()
    raw["attempts"][1]["attempt_no"] = 3
    with pytest.raises(ComposeAttemptError):
        ComposeProgress.from_dict(raw)
    raw = p.to_dict()
    raw["attempts"][0]["fail_detail"] = None
    with pytest.raises(ComposeAttemptError):
        ComposeProgress.from_dict(raw)
    raw = p.to_dict()
    raw["attempts"][0]["fail_detail"] = "compose_stalled"
    with pytest.raises(ValueError):
        ComposeProgress.from_dict(raw)


def test_deadline_from_durations() -> None:
    assert deadline_from_durations([]) == DEFAULT_ATTEMPT_DEADLINE == timedelta(minutes=15)
    # 20 samples 1..20 s: nearest-rank p95 = 19th smallest = 19 s -> 38 s
    assert deadline_from_durations(range(1, 21)) == timedelta(seconds=38)
    assert deadline_from_durations([30.0]) == timedelta(seconds=60)


def test_deadline_ignores_unusable_measurements() -> None:
    # PR #720 gate round 1, Obj-1-8.
    nan, inf = float("nan"), float("inf")
    assert deadline_from_durations([0.0]) == DEFAULT_ATTEMPT_DEADLINE
    assert deadline_from_durations([0.0, -1.0, nan, inf, -inf]) == DEFAULT_ATTEMPT_DEADLINE
    assert deadline_from_durations([inf, 30.0, 0.0]) == timedelta(seconds=60)
    assert deadline_from_durations([1e300]) == DEFAULT_ATTEMPT_DEADLINE


def test_restored_progress_with_duplicate_tokens_is_refused() -> None:
    # PR #721 gate round 1, Obj-1-5: a timed-out attempt 1 and a running attempt 2
    # sharing a token would let attempt 1's late result resolve attempt 2.
    tf = _tokens()
    p = _start(ComposeProgress(), tf=tf)
    p = expire(p, now=T0 + DL)
    p = _start(p, now=T0 + DL, tf=tf)
    raw = p.to_dict()
    raw["attempts"][1]["attempt_token"] = raw["attempts"][0]["attempt_token"]
    with pytest.raises(ComposeAttemptError, match="distinct"):
        ComposeProgress.from_dict(raw)
    raw = p.to_dict()
    raw["attempts"][1]["attempt_token"] = ""
    with pytest.raises(ComposeAttemptError, match="distinct"):
        ComposeProgress.from_dict(raw)


def test_start_refuses_a_reused_token() -> None:
    # PR #721 gate round 1, Obj-1-5: a new token never equals an earlier attempt's.
    p = _start(ComposeProgress(), tf=lambda: "same")
    p = expire(p, now=T0 + DL)
    with pytest.raises(ComposeAttemptError, match="reused"):
        _start(p, now=T0 + DL, tf=lambda: "same")
    with pytest.raises(ComposeAttemptError, match="reused"):
        _start(p, now=T0 + DL, tf=lambda: "")


def test_representable_but_overflowing_deadline_falls_back() -> None:
    # PR #721 gate round 1, Obj-1-6: 2e11 s gives a representable 4e11 s timedelta,
    # but T0 + 4e11 s is past datetime.max.
    deadline = deadline_from_durations([2e11])
    assert deadline == timedelta(seconds=4e11)
    with pytest.raises(OverflowError):
        _ = T0 + deadline
    p = start_attempt(ComposeProgress(), now=T0, deadline=deadline, token_factory=_tokens())
    assert _cur(p).deadline_at == T0 + DEFAULT_ATTEMPT_DEADLINE
