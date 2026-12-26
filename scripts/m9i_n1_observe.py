"""M-9i C3: the N1 observation — does the job kill the CLI before it would exit on its own?

Thread T-agent-context-redaction-and-post-chokepoint, msg-14007 C3 with msg-12508 Obj-38-1.
One observation is valid only when all three hold:

1. membership is checked through the job handle the wrapper owns (not a handle re-opened by
   name): ``IsProcessInJob(cli, job)`` must be true before the wait starts;
2. the CLI's natural exit is scheduled strictly after the observation deadline, so a CLI that
   ends on its own cannot be counted as killed by the job;
3. only ``WAIT_OBJECT_0`` counts as "the CLI ended". ``WAIT_TIMEOUT`` and ``WAIT_FAILED`` are
   recorded under their own outcome and never as success.

The Windows calls are injected (``Calls``), so the classification is unit-tested everywhere
(``tests/test_m9i_n1_observe.py``); ``WinCalls`` is the ctypes binding used for the real run.
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from typing import Any, Protocol

WAIT_OBJECT_0 = 0x0
WAIT_ABANDONED = 0x80
WAIT_TIMEOUT = 0x102
WAIT_FAILED = 0xFFFFFFFF

OUTCOME_ENDED = "ended"
OUTCOME_TIMEOUT = "timeout"
OUTCOME_FAILED = "wait_failed"
OUTCOME_OTHER = "wait_other"
OUTCOME_NOT_IN_JOB = "not_in_job"
OUTCOME_BAD_SCHEDULE = "bad_schedule"


class Calls(Protocol):
    def in_job(self, proc: int, job: int) -> bool: ...

    def wait_raw(self, h: int, timeout_ms: int) -> int: ...

    def last_error(self) -> int: ...


@dataclass(frozen=True)
class Observation:
    outcome: str
    wait_code: int | None = None
    last_error: int | None = None

    @property
    def success(self) -> bool:
        return self.outcome == OUTCOME_ENDED

    def as_record(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome,
            "success": self.success,
            "wait_code": self.wait_code,
            "last_error": self.last_error,
        }


def classify_wait(code: int) -> str:
    """Map a raw ``WaitForSingleObject`` result to an outcome; only WAIT_OBJECT_0 is "ended"."""
    code &= 0xFFFFFFFF
    if code == WAIT_OBJECT_0:
        return OUTCOME_ENDED
    if code == WAIT_TIMEOUT:
        return OUTCOME_TIMEOUT
    if code == WAIT_FAILED:
        return OUTCOME_FAILED
    return OUTCOME_OTHER


def observe(
    calls: Calls,
    *,
    cli: int,
    job: int,
    deadline_s: float,
    natural_exit_s: float,
) -> Observation:
    """One N1 observation; the order of the checks is the order of the docstring above."""
    if not natural_exit_s > deadline_s:
        return Observation(OUTCOME_BAD_SCHEDULE)
    if not calls.in_job(cli, job):
        return Observation(OUTCOME_NOT_IN_JOB)
    code = calls.wait_raw(cli, int(deadline_s * 1000)) & 0xFFFFFFFF
    outcome = classify_wait(code)
    err = calls.last_error() if outcome == OUTCOME_FAILED else None
    return Observation(outcome, wait_code=code, last_error=err)


class WinCalls:  # pragma: no cover - Windows only
    """ctypes binding of the three calls ``observe`` needs."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        self._c = ctypes
        k = ctypes.WinDLL("kernel32", use_last_error=True)
        hnd = wintypes.HANDLE
        k.IsProcessInJob.argtypes = [hnd, hnd, ctypes.POINTER(wintypes.BOOL)]
        k.IsProcessInJob.restype = wintypes.BOOL
        k.WaitForSingleObject.argtypes = [hnd, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        self._k = k

    def in_job(self, proc: int, job: int) -> bool:
        from ctypes import wintypes

        r = wintypes.BOOL()
        if not self._k.IsProcessInJob(proc, job, self._c.byref(r)):
            raise OSError(self._c.get_last_error(), "IsProcessInJob")
        return bool(r.value)

    def wait_raw(self, h: int, timeout_ms: int) -> int:
        return int(self._k.WaitForSingleObject(h, timeout_ms))

    def last_error(self) -> int:
        return int(self._c.get_last_error())


if __name__ == "__main__":  # pragma: no cover
    sys.exit("import this module from the N1 run; it has no CLI of its own")
