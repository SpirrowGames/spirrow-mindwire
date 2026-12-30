"""PR #776 gate round 1: the writer lock on its own (timeout, contention, PowerShell exclusion).

The sweep's own PowerShell writer is pinned here too
(``test_python_holder_blocks_the_sweep_writer``, moved in from PR #761). The tests that need the
Python dispatch / recovery writers live in ``tests/test_executor_inflight_lock.py``.
"""

from __future__ import annotations

import errno
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.executor_pool.inflight_lock import (
    LOCK_FILENAME,
    InflightLockTimeoutError,
    inflight_lock,
)
from spirrow_mindwire.executor_pool.inflight_lock import _try_lock as il_try_lock
from spirrow_mindwire.executor_pool.recover_verdict import CONDUCTOR_INFLIGHT_FILENAME
from spirrow_mindwire.executor_pool.remote_dispatch_ledger import (
    RemoteDispatch,
    RemoteDispatchLedger,
)

EXECUTOR = "sg-proof-dev-01"
_HAS_PWSH = shutil.which("pwsh") is not None
_PWSH = shutil.which("pwsh") or "pwsh"


def _hold(state: Path, release: threading.Event, held: threading.Event) -> None:
    with inflight_lock(state):
        held.set()
        release.wait(10)


def test_held_lock_times_out_and_ledger_is_unchanged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    led = RemoteDispatchLedger(tmp_path)
    led.add(RemoteDispatch("r0", EXECUTOR, "T-0"))
    before = led.path.read_text(encoding="utf-8")
    monkeypatch.setattr(
        "spirrow_mindwire.executor_pool.remote_dispatch_ledger.inflight_lock",
        lambda d: inflight_lock(d, timeout_s=0.2),
    )
    release, held = threading.Event(), threading.Event()
    t = threading.Thread(target=_hold, args=(tmp_path, release, held))
    t.start()
    try:
        assert held.wait(5)
        with pytest.raises(InflightLockTimeoutError):
            led.add(RemoteDispatch("r1", EXECUTOR, "T-1"))
        with pytest.raises(InflightLockTimeoutError):
            led.remove("r0")
        with pytest.raises(InflightLockTimeoutError), inflight_lock(tmp_path, timeout_s=0):
            pass
    finally:
        release.set()
        t.join()
    assert led.path.read_text(encoding="utf-8") == before


def test_lock_freed_after_deadline_is_not_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Objection 2: the holder lets go while the waiter sleeps past its deadline."""
    release, held = threading.Event(), threading.Event()
    t = threading.Thread(target=_hold, args=(tmp_path, release, held))
    t.start()
    assert held.wait(5)
    real_sleep = time.sleep

    def long_sleep(_s: float) -> None:
        release.set()
        t.join()
        real_sleep(0.05)

    monkeypatch.setattr(time, "sleep", long_sleep)
    entered = False
    with pytest.raises(InflightLockTimeoutError), inflight_lock(tmp_path, timeout_s=0.005):
        entered = True
    assert entered is False
    monkeypatch.setattr(time, "sleep", real_sleep)
    with inflight_lock(tmp_path, timeout_s=1):  # the lock was given back
        pass


def test_lock_got_by_a_retry_after_the_deadline_is_given_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 2, objection 2: the retry starts before the deadline and gets the real lock, and the
    clock passes the deadline while it does. The lock must be given back and the call must raise."""
    release, held = threading.Event(), threading.Event()
    t = threading.Thread(target=_hold, args=(tmp_path, release, held))
    t.start()
    assert held.wait(5)
    clock = [0.0]
    calls = [0]
    real_try = il_try_lock

    def try_lock(fh: Any) -> bool:
        calls[0] += 1
        if calls[0] == 1:
            return real_try(fh)  # real contention: the holder still has it
        release.set()
        t.join()
        got = real_try(fh)  # the real lock, now free
        assert got  # round 3 advisory: this attempt really took the lock
        clock[0] = 10.0  # ...and the deadline passes during this attempt
        return got

    monkeypatch.setattr("spirrow_mindwire.executor_pool.inflight_lock._try_lock", try_lock)
    monkeypatch.setattr(time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(time, "sleep", lambda _s: None)
    entered = False
    with pytest.raises(InflightLockTimeoutError), inflight_lock(tmp_path, timeout_s=1.0):
        entered = True
    assert entered is False
    assert calls[0] == 2
    monkeypatch.undo()
    with inflight_lock(tmp_path, timeout_s=0):  # given back: free on the very first attempt
        pass


def test_concurrent_ledger_mutations_lose_nothing(tmp_path: Path) -> None:
    ledger = RemoteDispatchLedger(tmp_path)
    ledger.add(RemoteDispatch("run-0", EXECUTOR, "T-0", "req-0"))
    threads = [
        threading.Thread(
            target=lambda n=n: ledger.add(RemoteDispatch(f"run-{n}", EXECUTOR, f"T-{n}"))
        )
        for n in range(1, 21)
    ]
    threads.append(threading.Thread(target=lambda: ledger.remove("run-0")))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {d.run_id for d in ledger.load()} == {f"run-{n}" for n in range(1, 21)}


def _ps_env(path: Path) -> dict[str, str]:
    # The path goes in through the environment, not the script text (round 2, objection 3).
    return {**os.environ, "MW_LOCK_PATH": str(path)}


def _ps_open(hold_s: float) -> str:
    return (
        "try { $f = [IO.File]::Open($env:MW_LOCK_PATH, 'OpenOrCreate', 'ReadWrite', 'None') } "
        "catch { exit 9 }; [Console]::Out.WriteLine('held'); [Console]::Out.Flush(); "
        f"Start-Sleep -Milliseconds {int(hold_s * 1000)}; $f.Close(); exit 0"
    )


@pytest.mark.skipif(not _HAS_PWSH, reason="pwsh not installed")
def test_python_holder_blocks_a_fileshare_none_open(tmp_path: Path) -> None:
    lock = tmp_path / LOCK_FILENAME
    with inflight_lock(tmp_path):
        held = subprocess.run(
            [_PWSH, "-NoProfile", "-Command", _ps_open(0)], check=False, env=_ps_env(lock)
        )
    assert held.returncode == 9
    free = subprocess.run(
        [_PWSH, "-NoProfile", "-Command", _ps_open(0)], check=False, env=_ps_env(lock)
    )
    assert free.returncode == 0


@pytest.mark.skipif(not _HAS_PWSH, reason="pwsh not installed")
def test_fileshare_none_holder_blocks_python(tmp_path: Path) -> None:
    tmp_path.mkdir(exist_ok=True)
    lock = tmp_path / LOCK_FILENAME
    proc = subprocess.Popen(
        [_PWSH, "-NoProfile", "-Command", _ps_open(4)],
        stdout=subprocess.PIPE,
        text=True,
        env=_ps_env(lock),
    )
    try:
        assert proc.stdout is not None
        assert proc.stdout.readline().strip() == "held"
        with pytest.raises(InflightLockTimeoutError), inflight_lock(tmp_path, timeout_s=0.5):
            pass
    finally:
        assert proc.wait(30) == 0
    with inflight_lock(tmp_path, timeout_s=1):
        pass


def _ps_sweep_write() -> str:
    # Lib and ledger paths go in through the environment, not the script text (round 2, obj 3).
    return (
        ". $env:MW_INFLIGHT_LIB; $r = Update-InflightLedger -Path $env:MW_LOCK_PATH -NowIso "
        "'2026-12-26T00:00:00Z' -LockTimeoutMs 300 -Mutate { param($rows) "
        "$rows['x'] = [ordered]@{ project = 'p' } }; if ($r.ok) { exit 0 } else { exit 9 }"
    )


@pytest.mark.skipif(not _HAS_PWSH, reason="pwsh not installed")
def test_python_holder_blocks_the_sweep_writer(tmp_path: Path) -> None:
    """PR #761: the sweep's ``Update-InflightLedger`` waits for the Python writer lock."""
    path = tmp_path / CONDUCTOR_INFLIGHT_FILENAME
    path.write_text("{}", encoding="utf-8")
    lib = Path(__file__).resolve().parent.parent / "deploy" / "lib" / "InflightLedger.ps1"
    env = {**_ps_env(path), "MW_INFLIGHT_LIB": str(lib)}
    cmd = [_PWSH, "-NoProfile", "-Command", _ps_sweep_write()]
    with inflight_lock(tmp_path):
        held = subprocess.run(cmd, check=False, env=env)
    assert held.returncode == 9
    assert path.read_text(encoding="utf-8") == "{}"
    free = subprocess.run(cmd, check=False, env=env)
    assert free.returncode == 0
    assert "x" in json.loads(path.read_text(encoding="utf-8"))


def test_non_contention_lock_error_is_raised(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Objection 5: a lock call that fails for another reason is not retried as contention."""
    if sys.platform == "win32":
        import msvcrt

        def bad(*_a: object) -> None:
            raise OSError(errno.EBADF, "bad file descriptor")

        monkeypatch.setattr(msvcrt, "locking", bad)
    else:
        import fcntl

        def bad(*_a: object) -> None:
            raise OSError(errno.ENOLCK, "no locks available")

        monkeypatch.setattr(fcntl, "flock", bad)
    start = time.monotonic()
    with pytest.raises(OSError) as info, inflight_lock(tmp_path, timeout_s=5):
        pass
    assert not isinstance(info.value, InflightLockTimeoutError)
    assert time.monotonic() - start < 2
