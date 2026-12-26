"""M-9i C3: the N1 observation's classification (msg-14007 C3, msg-12508 Obj-38-1)."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


n1 = _load("m9i_n1_observe")


class FakeCalls:
    def __init__(self, *, in_job: bool = True, code: int = 0, err: int = 6) -> None:
        self._in_job = in_job
        self._code = code
        self._err = err
        self.log: list[tuple[Any, ...]] = []

    def in_job(self, proc: int, job: int) -> bool:
        self.log.append(("in_job", proc, job))
        return self._in_job

    def wait_raw(self, h: int, timeout_ms: int) -> int:
        self.log.append(("wait", h, timeout_ms))
        return self._code

    def last_error(self) -> int:
        self.log.append(("last_error",))
        return self._err


def _obs(calls: FakeCalls, deadline: float = 2.0, natural: float = 30.0) -> Any:
    return n1.observe(calls, cli=11, job=22, deadline_s=deadline, natural_exit_s=natural)


def test_only_wait_object_0_counts_as_success() -> None:
    o = _obs(FakeCalls(code=n1.WAIT_OBJECT_0))
    assert o.success and o.outcome == n1.OUTCOME_ENDED and o.wait_code == 0


@pytest.mark.parametrize(
    ("code", "outcome"),
    [
        (0x102, "timeout"),
        (0xFFFFFFFF, "wait_failed"),
        (-1, "wait_failed"),
        (0x80, "wait_other"),
        (1, "wait_other"),
    ],
)
def test_other_wait_results_are_recorded_separately_and_never_success(
    code: int, outcome: str
) -> None:
    o = _obs(FakeCalls(code=code))
    assert o.outcome == outcome
    assert not o.success
    assert o.as_record()["success"] is False


def test_wait_failed_records_last_error_and_timeout_does_not() -> None:
    failed = _obs(FakeCalls(code=0xFFFFFFFF, err=6))
    assert failed.last_error == 6
    timeout = _obs(FakeCalls(code=0x102))
    assert timeout.last_error is None


def test_membership_is_checked_with_the_given_job_handle_before_waiting() -> None:
    calls = FakeCalls()
    _obs(calls, deadline=2.5)
    assert calls.log == [("in_job", 11, 22), ("wait", 11, 2500)]


def test_not_in_job_does_not_wait() -> None:
    calls = FakeCalls(in_job=False)
    o = _obs(calls)
    assert o.outcome == n1.OUTCOME_NOT_IN_JOB and not o.success
    assert calls.log == [("in_job", 11, 22)]


@pytest.mark.parametrize(("deadline", "natural"), [(5.0, 5.0), (5.0, 1.0)])
def test_natural_exit_not_after_deadline_is_rejected_before_any_call(
    deadline: float, natural: float
) -> None:
    calls = FakeCalls()
    o = _obs(calls, deadline=deadline, natural=natural)
    assert o.outcome == n1.OUTCOME_BAD_SCHEDULE and not o.success
    assert calls.log == []
