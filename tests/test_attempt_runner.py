"""One composer attempt per call, with compose-progress persisted per request.

Thread T-decision-composer-prompt-v4-question-etiquette, rev.7 §0/§7 (msg-12884),
ruling A (msg-12880). One test per ``compose_progress`` value the runner reports.
"""

from __future__ import annotations

import contextlib
import dataclasses
import json
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decision_request.attempt_runner import (
    ReferralEligibility,
    compose_attempt,
    progress_path,
)
from spirrow_mindwire.decision_request.cli import compose_once, main
from spirrow_mindwire.decision_request.ports import DecisionRequestComposer
from spirrow_mindwire.decision_request.recovery_contract import ComposeFailedDetail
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
    eligibility: ReferralEligibility = lambda env: None,
) -> DecisionRequestEnvelope:
    def probe(owner: dict[str, Any] | None) -> bool | None:
        return probe_result

    return compose_attempt(
        composer,
        REQ,
        progress_dir=tmp_path,
        run_once=run_once,
        referral_eligibility=eligibility,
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
    first = _run(StubComposer(), tmp_path, clock)
    calls: list[int] = []

    def counting(c: DecisionRequestComposer, r: DecisionRequestInput) -> DecisionRequestEnvelope:
        calls.append(1)
        return compose_once(c, r)

    env = _run(StubComposer(), tmp_path, clock, run_once=counting)
    assert calls == []
    assert env.extras["compose_progress"] == "already_done"
    # PR #720 gate round 1, Obj-1-2: the stored result is delivered again, so a crash
    # between the ``done`` write and the caller's delivery loses nothing.
    assert env.output == first.output and env.output is not None
    assert env.signature == first.signature
    assert env.composer_status is ComposerStatus.OK


def test_done_record_carries_its_result_in_the_same_write(tmp_path: Path) -> None:
    _run(StubComposer(), tmp_path, Clock())
    rec = _record(tmp_path)
    assert rec["progress"]["attempts"][-1]["state"] == "done"
    stored = DecisionRequestEnvelope.from_json(rec["result"])
    assert stored.output is not None and stored.extras["compose_progress"] == "done"


def _referred(c: DecisionRequestComposer, r: DecisionRequestInput) -> DecisionRequestEnvelope:
    env = compose_once(c, r)
    return dataclasses.replace(
        env,
        composer_status=ComposerStatus.REFERRED,
        output=None,
        tail_used=0,
        error="referred back to the agents (means_only)",
        extras={
            **env.extras,
            "cost_usd": "0.01",
            "composer_route": "refer_back",
            "refer_back_kind": "means_only",
            "refer_back_reason": "a means",
            "refer_back_goal": "msg-1",
            "refer_back_tier_c_substituted": "false",
        },
    )


_REFER_KEYS = (
    "composer_route",
    "refer_back_kind",
    "refer_back_reason",
    "refer_back_goal",
    "refer_back_tier_c_substituted",
)


def test_eligible_referral_is_done(tmp_path: Path) -> None:
    env = _run(StubComposer(), tmp_path, Clock(), run_once=_referred)
    assert env.composer_status is ComposerStatus.REFERRED
    assert env.extras["compose_progress"] == "done"
    assert env.extras["refer_back_kind"] == "means_only"


@pytest.mark.parametrize(
    "detail",
    [
        ComposeFailedDetail.MONTHLY_CAP,
        ComposeFailedDetail.ALREADY_REFERRED,
        ComposeFailedDetail.AUTHOR_INELIGIBLE,
        ComposeFailedDetail.EMERGENCY_STOP,
    ],
)
def test_ineligible_referral_fails_the_attempt(tmp_path: Path, detail: ComposeFailedDetail) -> None:
    # PR #720 gate round 1, Obj-1-3: a refer-back that cannot be posted is a failed
    # attempt with its detail, never ``done``.
    clock = Clock()
    for n in range(1, 4):
        env = _run(
            StubComposer(), tmp_path, clock, run_once=_referred, eligibility=lambda e: detail
        )
        assert env.output is None
        assert env.composer_status is ComposerStatus.ERROR
        assert env.error == f"refer-back not posted: {detail.value}"
        assert not any(k in env.extras for k in _REFER_KEYS)
        assert env.extras["compose_fail_detail"] == detail.value
        assert env.extras["compose_progress"] == ("retry_pending" if n < 3 else "compose_failed")
    assert env.extras["recovery_detail"] == detail.value


def test_late_referral_carries_no_referral(tmp_path: Path) -> None:
    # PR #720 gate round 1, Obj-1-5.
    clock = Clock()

    def slow(c: DecisionRequestComposer, r: DecisionRequestInput) -> DecisionRequestEnvelope:
        env = _referred(c, r)
        clock.t += DL + timedelta(seconds=1)
        return env

    env = _run(StubComposer(), tmp_path, clock, run_once=slow)
    assert env.composer_status is ComposerStatus.TIMEOUT
    assert env.error == "composer result discarded: attempt deadline passed"
    assert not any(k in env.extras for k in _REFER_KEYS)
    assert env.extras["cost_usd"] == "0.01"  # execution telemetry is kept
    assert env.extras["compose_late_result"] == "late_result_discarded"


def test_result_of_a_superseded_attempt_is_not_taken(tmp_path: Path) -> None:
    # PR #720 gate round 1, Obj-1-1: the record is read again before a result is taken.
    # While call A's composer runs, call B judges A's process gone, claims attempt 2 and
    # resolves the request; A's result then has a stale token and changes nothing.
    clock = Clock()
    inner: list[DecisionRequestEnvelope] = []

    def a_once(c: DecisionRequestComposer, r: DecisionRequestInput) -> DecisionRequestEnvelope:
        inner.append(_run(StubComposer(), tmp_path, clock, probe_result=False))
        return compose_once(c, r)

    a = _run(StubComposer(), tmp_path, clock, run_once=a_once)
    assert inner[0].extras["compose_progress"] == "done"
    assert inner[0].extras["compose_attempts"] == "2"
    assert a.output is None and a.extras["compose_progress"] == "already_done"
    rec = _record(tmp_path)
    assert [x["state"] for x in rec["progress"]["attempts"]] == ["failed", "done"]
    assert (
        rec["result"]["extras"]["compose_attempt_token"]
        == (rec["progress"]["attempts"][1]["attempt_token"])
    )


def test_concurrent_calls_claim_one_attempt(tmp_path: Path) -> None:
    # PR #720 gate round 1, Obj-1-1: many calls at once, one attempt, one composer run.
    n = 8
    barrier = threading.Barrier(n)
    calls: list[int] = []
    results: list[DecisionRequestEnvelope] = []
    lock = threading.Lock()

    def slow(c: DecisionRequestComposer, r: DecisionRequestInput) -> DecisionRequestEnvelope:
        with lock:
            calls.append(1)
        time.sleep(0.3)
        return compose_once(c, r)

    def worker() -> None:
        barrier.wait()
        env = _run(StubComposer(), tmp_path, Clock(), probe_result=True, run_once=slow)
        with lock:
            results.append(env)

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(calls) == 1
    states = sorted(e.extras["compose_progress"] for e in results)
    assert states.count("done") == 1
    assert set(states) <= {"done", "waiting", "already_done"}
    assert len(_record(tmp_path)["progress"]["attempts"]) == 1
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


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


def _cli_payload() -> str:
    return json.dumps(
        {
            "schema_version": 1,
            "project": "p",
            "thread_id": "T-x",
            "last_msg_id": "msg-2",
            "stop_reason": "human",
            "rounds": 1,
            "thread_title": "t",
            "tail_requested": 0,
            "total_messages": 0,
            "tail": [],
        }
    )


@pytest.mark.parametrize("value", ["0", "-1", "nan", "inf", "-inf", "1e300"])
def test_cli_rejects_invalid_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: str
) -> None:
    # PR #720 gate round 1, Obj-1-9: a usage error, before any progress file.
    from io import StringIO

    monkeypatch.setattr("sys.stdin", StringIO(_cli_payload()))
    with pytest.raises(SystemExit) as exc:
        main(["--progress-dir", str(tmp_path), f"--attempt-deadline-seconds={value}"])
    assert exc.value.code == 2
    assert list(tmp_path.iterdir()) == []


def test_cli_refuses_v4_with_progress_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # PR #720 gate round 1, Obj-1-3 (cut): no refer-back eligibility verdict is wired yet.
    from io import StringIO

    monkeypatch.setattr("sys.stdin", StringIO(_cli_payload()))
    with pytest.raises(SystemExit) as exc:
        main(["--progress-dir", str(tmp_path), "--prompt-version", "4"])
    assert exc.value.code == 2
    assert list(tmp_path.iterdir()) == []
