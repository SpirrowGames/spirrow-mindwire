"""Exit evidence from the implementer's Job Object.

Thread: T-duplicate-dispatch-onto-one-thread-has-no-detector.

Design v8 (Bohr msg-10358, Einstein msg-10359, and Einstein's PR-A go): a session row may be
ended only when the Job's ``ActiveProcesses`` is read as 0 after the Job was told to terminate,
before its handle closes. ``HALTED`` and a returning ``TerminateJobObject`` are not evidence.

Two layers:

* **Real Job** (Windows only): a real Job Object, real processes, the real query. The non-zero
  cases never depend on how fast a terminate finishes — they pass a terminate that does nothing,
  so the processes are certainly alive while the count is read (Einstein's PR-A go).
* **Seams** (every platform): the read failing, the handle already closed, the deadline, and a
  terminate that raises — paths a real Job cannot be made to take on demand.
"""

from __future__ import annotations

import subprocess
import sys
import time
from typing import Any

import pytest

from spirrow_mindwire.adapters import _sdk_job_hook
from spirrow_mindwire.adapters._sdk_job_hook import JobState, terminate_and_confirm_exit

_WINDOWS = sys.platform == "win32"
_PY = getattr(sys, "_base_executable", None) or sys.executable

# A child that stays alive until we write a line to it, so it cannot exit before it is in the Job.
_WAIT_FOR_LINE = "import sys; sys.stdin.readline()"
# A parent that, once released, starts a long-lived grandchild and exits at once — "the CLI ended,
# only its descendants are left". The grandchild inherits the Job (no breakaway).
_SPAWN_GRANDCHILD_AND_EXIT = (
    "import subprocess, sys; sys.stdin.readline(); "
    f"p = subprocess.Popen([{_PY!r}, '-c', 'import time; time.sleep(120)']); "
    "print(p.pid, flush=True)"
)


def _noop_terminate(_handle: int) -> None:
    """A terminate that does nothing: whatever is in the Job stays alive while it is read."""


def _spawn_in_job(state: JobState, code: str) -> subprocess.Popen[str]:
    import win32api
    import win32job

    proc = subprocess.Popen(
        [_PY, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    h = win32api.OpenProcess(
        _sdk_job_hook._PROCESS_SET_QUOTA | _sdk_job_hook._PROCESS_TERMINATE, False, proc.pid
    )
    try:
        assert state.handle is not None
        win32job.AssignProcessToJobObject(state.handle, h)
    finally:
        win32api.CloseHandle(h)
    return proc


def _release(proc: subprocess.Popen[str]) -> None:
    assert proc.stdin is not None
    proc.stdin.write("\n")
    proc.stdin.flush()


def _wait_count(handle: int, want: int, timeout_s: float = 10.0) -> int:
    deadline = time.monotonic() + timeout_s
    while True:
        n = _sdk_job_hook.read_active_processes(handle)
        if n == want or time.monotonic() >= deadline:
            return n
        time.sleep(0.05)


def _pid_alive(pid: int) -> bool:
    import psutil

    try:
        return bool(psutil.Process(pid).status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


def _wait_dead(pid: int, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while _pid_alive(pid):
        if time.monotonic() >= deadline:
            return False
        time.sleep(0.05)
    return True


@pytest.fixture
def job() -> Any:
    state = _sdk_job_hook.create_job("test-exit-evidence")
    yield state
    _sdk_job_hook.close_handle(state)  # KILL_ON_JOB_CLOSE reaps anything a test left behind


# --------------------------------------------------------------------------- #
# Real Job
# --------------------------------------------------------------------------- #


@pytest.mark.skipif(not _WINDOWS, reason="Windows Job Objects are Win32-only")
def test_real_job_every_process_finished_is_evidence(job: JobState) -> None:
    proc = _spawn_in_job(job, _WAIT_FOR_LINE)
    _release(proc)
    proc.wait(timeout=30)
    assert job.handle is not None
    assert _wait_count(job.handle, 0) == 0

    assert terminate_and_confirm_exit(job) is True
    assert job.handle is not None  # the handle is not closed here; close_handle does that


@pytest.mark.skipif(not _WINDOWS, reason="Windows Job Objects are Win32-only")
def test_real_job_live_child_is_not_evidence(job: JobState) -> None:
    proc = _spawn_in_job(job, _WAIT_FOR_LINE)
    assert job.handle is not None
    assert _sdk_job_hook.read_active_processes(job.handle) > 0

    # The child is blocked on stdin and the terminate does nothing, so it is alive for every read.
    assert terminate_and_confirm_exit(job, terminate=_noop_terminate, timeout_s=0.3) is False
    assert proc.poll() is None

    # The real terminate reaps it, and only then is there evidence.
    assert terminate_and_confirm_exit(job) is True
    proc.wait(timeout=30)


@pytest.mark.skipif(not _WINDOWS, reason="Windows Job Objects are Win32-only")
def test_real_job_cli_gone_descendant_left_is_not_evidence(job: JobState) -> None:
    parent = _spawn_in_job(job, _SPAWN_GRANDCHILD_AND_EXIT)
    _release(parent)
    assert parent.stdout is not None
    grandchild_pid = int(parent.stdout.readline())
    parent.wait(timeout=30)
    assert parent.returncode == 0
    assert _pid_alive(grandchild_pid)

    # The "CLI" has exited; its descendant is still in the Job, so the count is not 0.
    assert job.handle is not None
    assert _sdk_job_hook.read_active_processes(job.handle) > 0
    assert terminate_and_confirm_exit(job, terminate=_noop_terminate, timeout_s=0.3) is False
    assert _pid_alive(grandchild_pid)

    assert terminate_and_confirm_exit(job) is True
    # The process object is signalled a moment after the Job's count drops (measured ~0.1 s):
    # termination is under way and runs no more user code, so this only waits for the signal.
    assert _wait_dead(grandchild_pid)


# --------------------------------------------------------------------------- #
# Seams (every platform)
# --------------------------------------------------------------------------- #


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def monotonic(self) -> float:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += s


def test_closed_handle_is_not_evidence() -> None:
    state = JobState(handle=None, session_id="s")
    assert (
        terminate_and_confirm_exit(state, terminate=_noop_terminate, read_active=lambda h: 0)
        is False
    )


def test_failed_read_is_not_evidence() -> None:
    def boom(_h: int) -> int:
        raise OSError("query failed")

    state = JobState(handle=0xB001, session_id="s")
    assert terminate_and_confirm_exit(state, terminate=_noop_terminate, read_active=boom) is False


def test_nonzero_until_deadline_is_not_evidence() -> None:
    clock = _Clock()
    reads: list[float] = []

    def always_one(_h: int) -> int:
        reads.append(clock.t)
        return 1

    state = JobState(handle=0xB002, session_id="s")
    got = terminate_and_confirm_exit(
        state,
        terminate=_noop_terminate,
        read_active=always_one,
        timeout_s=1.0,
        poll_s=0.25,
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    assert got is False
    assert reads[-1] >= 1.0  # it kept reading up to the bound, then gave up


def test_zero_after_draining_is_evidence() -> None:
    counts = iter([3, 1, 0])
    clock = _Clock()
    state = JobState(handle=0xB003, session_id="s")
    got = terminate_and_confirm_exit(
        state,
        terminate=_noop_terminate,
        read_active=lambda h: next(counts),
        monotonic=clock.monotonic,
        sleep=clock.sleep,
    )
    assert got is True


def test_terminate_failure_alone_decides_nothing() -> None:
    def refuse(_h: int) -> None:
        raise OSError("terminate failed")

    state = JobState(handle=0xB004, session_id="s")
    assert terminate_and_confirm_exit(state, terminate=refuse, read_active=lambda h: 0) is True
    assert (
        terminate_and_confirm_exit(state, terminate=refuse, read_active=lambda h: 2, timeout_s=0)
        is False
    )
