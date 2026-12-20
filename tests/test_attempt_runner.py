"""One composer attempt per call, with compose-progress persisted per request.

Thread T-decision-composer-prompt-v4-question-etiquette, rev.7 §0/§7 (msg-12884),
ruling A (msg-12880). One test per ``compose_progress`` value the runner reports.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.decision_request.attempt_runner import compose_attempt, progress_path
from spirrow_mindwire.decision_request.cli import compose_once
from spirrow_mindwire.decision_request.ports import DecisionRequestComposer
from spirrow_mindwire.decision_request.stub import FailingStubComposer, StubComposer
from spirrow_mindwire.decision_request.value_objects import (
    ComposerStatus,
    DecisionRequestEnvelope,
    DecisionRequestInput,
)

T0 = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
DL = timedelta(minutes=15)

REQ = DecisionRequestInput(
    project="p",
    thread_id="T-x",
    last_msg_id="msg-2",
    stop_reason="human",
    rounds=1,
    thread_title="t",
    tail=(),
    tail_requested=0,
    total_messages=0,
)


class Clock:
    def __init__(self) -> None:
        self.t = T0

    def __call__(self) -> datetime:
        return self.t


def _run(
    composer: DecisionRequestComposer,
    tmp_path: Path,
    clock: Clock,
    *,
    probe_result: bool | None = False,
    run_once: Callable[
        [DecisionRequestComposer, DecisionRequestInput], DecisionRequestEnvelope
    ] = compose_once,
) -> DecisionRequestEnvelope:
    def probe(owner: dict[str, Any] | None) -> bool | None:
        return probe_result

    return compose_attempt(
        composer,
        REQ,
        progress_dir=tmp_path,
        run_once=run_once,
        deadline=DL,
        now=clock,
        probe=probe,
        owner=lambda: {"pid": 1, "create_time": 0.0},
    )


def _record(tmp_path: Path) -> dict[str, Any]:
    data: dict[str, Any] = json.loads(progress_path(tmp_path, REQ).read_text(encoding="utf-8"))
    return data


def test_ok_on_first_attempt_is_done(tmp_path: Path) -> None:
    env = _run(StubComposer(), tmp_path, Clock())
    assert env.composer_status is ComposerStatus.OK and env.output is not None
    assert env.extras["compose_progress"] == "done"
    assert env.extras["compose_attempts"] == "1"
    assert _record(tmp_path)["progress"]["attempts"][0]["state"] == "done"


def test_failure_then_success_is_retry_pending_then_done(tmp_path: Path) -> None:
    clock = Clock()
    env1 = _run(FailingStubComposer("error"), tmp_path, clock)
    assert env1.output is None
    assert env1.extras["compose_progress"] == "retry_pending"
    assert env1.extras["compose_fail_detail"] == "validation"
    env2 = _run(StubComposer(), tmp_path, clock)
    assert env2.composer_status is ComposerStatus.OK
    assert env2.extras["compose_progress"] == "done"
    assert env2.extras["compose_attempts"] == "2"


def test_three_timeouts_is_compose_failed_timeout(tmp_path: Path) -> None:
    clock = Clock()
    for _ in range(3):
        env = _run(FailingStubComposer("timeout"), tmp_path, clock)
        clock.t += DL
    assert env.output is None
    assert env.extras["compose_progress"] == "compose_failed"
    assert env.extras["recovery_class"] == "compose_failed"
    assert env.extras["recovery_detail"] == "timeout"
    # a fourth call does not run the composer again
    again = _run(StubComposer(), tmp_path, clock)
    assert again.output is None and again.extras["compose_progress"] == "compose_failed"


def test_late_ok_result_is_discarded(tmp_path: Path) -> None:
    clock = Clock()

    def slow_once(c: DecisionRequestComposer, r: DecisionRequestInput) -> DecisionRequestEnvelope:
        env = compose_once(c, r)
        clock.t += DL + timedelta(seconds=1)  # the result comes back past the deadline
        return env

    env = _run(StubComposer(), tmp_path, clock, run_once=slow_once)
    assert env.output is None
    assert env.composer_status is ComposerStatus.TIMEOUT
    assert env.extras["compose_late_result"] == "late_result_discarded"
    assert env.extras["compose_fail_detail"] == "timeout"
    assert env.extras["compose_progress"] == "retry_pending"


def test_done_request_is_never_resolved_twice(tmp_path: Path) -> None:
    clock = Clock()
    _run(StubComposer(), tmp_path, clock)
    calls: list[int] = []

    def counting(c: DecisionRequestComposer, r: DecisionRequestInput) -> DecisionRequestEnvelope:
        calls.append(1)
        return compose_once(c, r)

    env = _run(StubComposer(), tmp_path, clock, run_once=counting)
    assert calls == []
    assert env.output is None and env.extras["compose_progress"] == "already_done"


def _leave_running(tmp_path: Path, clock: Clock) -> None:
    """Simulate a call that wrote ``running`` and then died inside the composer."""

    def die(c: DecisionRequestComposer, r: DecisionRequestInput) -> DecisionRequestEnvelope:
        raise SystemExit("killed")

    with contextlib.suppress(SystemExit):
        _run(StubComposer(), tmp_path, clock, run_once=die)
    assert _record(tmp_path)["progress"]["attempts"][-1]["state"] == "running"


def test_running_attempt_of_a_dead_process_is_interrupted(tmp_path: Path) -> None:
    clock = Clock()
    _leave_running(tmp_path, clock)
    env = _run(StubComposer(), tmp_path, clock, probe_result=False)
    first = _record(tmp_path)["progress"]["attempts"][0]
    assert first["fail_detail"] == "interrupted"
    assert env.composer_status is ComposerStatus.OK
    assert env.extras["compose_attempts"] == "2"


def test_running_attempt_of_unknown_process_waits_for_deadline(tmp_path: Path) -> None:
    clock = Clock()
    _leave_running(tmp_path, clock)
    clock.t = T0 + timedelta(minutes=1)
    waiting = _run(StubComposer(), tmp_path, clock, probe_result=None)
    assert waiting.output is None and waiting.extras["compose_progress"] == "waiting"
    clock.t = T0 + DL
    env = _run(StubComposer(), tmp_path, clock, probe_result=None)
    assert _record(tmp_path)["progress"]["attempts"][0]["fail_detail"] == "timeout"
    assert env.extras["compose_progress"] == "done"


def test_requests_with_different_heads_are_separate(tmp_path: Path) -> None:
    other = REQ.__class__(**{**REQ.__dict__, "last_msg_id": "msg-3"})
    assert progress_path(tmp_path, REQ) != progress_path(tmp_path, other)
