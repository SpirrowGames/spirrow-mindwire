"""One writer at a time for ``state/conductor-inflight.json`` and
``state/remote-dispatch-ledger.json``
(ADR-2026-10-09-23 unit 4c-3b, PR #761 gate round 1 objection 4).

Every read-modify-write of either file — the sweep's ``Update-InflightLedger``
(``deploy/lib/InflightLedger.ps1``), :func:`.remote_dispatch.record_dispatch` and
:func:`.recover_rows.recover_completed` — holds an exclusive lock on the sibling file
``state/conductor-inflight.lock`` for the whole update. The lock is an OS file lock, so a process
that dies releases it; the lock file itself is never deleted.

Python and PowerShell meet on the same primitive: on Windows a ``FileShare.None`` open (PS) fails
while any other handle is open, and this module both opens the file and takes ``msvcrt.locking`` on
byte 0 (Python against Python); on POSIX both sides take ``flock(LOCK_EX)`` (.NET maps
``FileShare.None`` to it). Waiting past ``timeout_s`` raises :class:`InflightLockTimeoutError`, so a
writer that cannot get the lock writes nothing. Pinned by
``tests/test_executor_inflight_lock.py::test_held_lock_blocks_dispatch_and_writes_nothing`` and
``tests/test_executor_inflight_lock.py::test_concurrent_dispatch_and_recovery_lose_nothing``.
"""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

LOCK_FILENAME = "conductor-inflight.lock"


class InflightLockTimeoutError(TimeoutError):
    """The writer lock was not acquired in time; nothing was written."""


def _try_lock(fh: IO[bytes]) -> bool:
    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True
    else:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True


def _unlock(fh: IO[bytes]) -> None:
    if sys.platform == "win32":
        import msvcrt

        fh.seek(0)
        msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
    else:
        import fcntl

        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


@contextmanager
def inflight_lock(state_dir: Path, *, timeout_s: float = 10.0) -> Iterator[None]:
    """Hold the shared writer lock for ``state_dir`` (see module docstring)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    path = state_dir / LOCK_FILENAME
    deadline = time.monotonic() + timeout_s
    while True:
        fh: IO[bytes] | None = None
        try:
            fh = open(path, "a+b")  # noqa: SIM115 - held for the whole block
        except PermissionError:
            fh = None  # a PS FileShare.None holder
        if fh is not None:
            fh.seek(0)
            if _try_lock(fh):
                break
            fh.close()
        if time.monotonic() >= deadline:
            raise InflightLockTimeoutError(f"{path}: writer lock not acquired in {timeout_s}s")
        time.sleep(0.02)
    try:
        yield
    finally:
        try:
            _unlock(fh)
        finally:
            fh.close()


def unique_tmp(path: Path) -> Path:
    """A temp path next to ``path`` that no other writer shares (objection 4)."""
    return path.with_name(f"{path.name}.tmp-{os.getpid()}-{time.monotonic_ns()}")
