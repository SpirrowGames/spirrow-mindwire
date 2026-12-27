"""M-9i N1 harness (msg-12507 N1): the "reaped" rule and the step-1 membership hand-off."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


n1h = _load("m9i_n1_harness")
n1 = _load("m9i_n1_observe")

FULL = {
    "response_complete": 1,
    "child_alive_before_end": 1,
    "child_in_job_before_end": 1,
    "observer_job_closed": 1,
    "launcher_ended": 1,
    "outcome": n1.OUTCOME_ENDED,
}


def test_reaped_needs_every_condition() -> None:
    assert n1h.reaped(FULL)
    for key in FULL:
        missing = {k: v for k, v in FULL.items() if k != key}
        assert not n1h.reaped(missing), key
        if key == "outcome":
            for other in (n1.OUTCOME_TIMEOUT, n1.OUTCOME_FAILED, n1.OUTCOME_OTHER):
                assert not n1h.reaped({**FULL, "outcome": other})
        else:
            assert not n1h.reaped({**FULL, key: 0}), key


class _Fake:
    def __init__(self, code: int) -> None:
        self.code = code
        self.waited: list[tuple[int, int]] = []

    def wait_raw(self, hnd: int, timeout_ms: int) -> int:
        self.waited.append((hnd, timeout_ms))
        return self.code

    def last_error(self) -> int:
        return 5


@pytest.mark.parametrize("in_job", [True, False])
def test_step_one_membership_is_what_observe_sees(in_job: bool) -> None:
    calls = n1h.StepOneCalls.__new__(n1h.StepOneCalls)
    calls._in_job = in_job
    calls._win = _Fake(n1.WAIT_OBJECT_0)
    obs = n1.observe(calls, cli=7, job=0, deadline_s=5.0, natural_exit_s=110.0)
    if in_job:
        assert obs.outcome == n1.OUTCOME_ENDED
        assert calls._win.waited == [(7, 5000)]
    else:
        assert obs.outcome == n1.OUTCOME_NOT_IN_JOB
        assert calls._win.waited == []


def test_short_remaining_sleep_is_a_bad_schedule() -> None:
    calls = n1h.StepOneCalls.__new__(n1h.StepOneCalls)
    calls._in_job = True
    calls._win = _Fake(n1.WAIT_OBJECT_0)
    obs = n1.observe(calls, cli=7, job=0, deadline_s=5.0, natural_exit_s=4.0)
    assert obs.outcome == n1.OUTCOME_BAD_SCHEDULE


def test_every_observe_outcome_has_its_own_count() -> None:
    """Obj-45-2: each outcome observe can return is tallied apart (none folded into another)."""
    names = [v for k, v in vars(n1).items() if k.startswith("OUTCOME_")]
    assert sorted(n1h.OUTCOMES) == sorted(names)
    assert len(set(n1h.OUTCOMES)) == len(n1h.OUTCOMES)
