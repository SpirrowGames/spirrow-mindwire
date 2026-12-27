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
``FileShare.None`` to it). The first attempt is always made, even with ``timeout_s=0``; a retry is
never started, and a lock got by a retry is never kept, once ``timeout_s`` has passed: the caller
gets :class:`InflightLockTimeoutError` and writes nothing. Only a contention error is retried; any
other ``OSError`` from the lock call is raised as it is (PR #776 gate round 1, objections 2 and 5).

Pinned by (all in ``tests/test_executor_inflight_lock_core.py``):
``test_held_lock_times_out_and_ledger_is_unchanged``,
``test_lock_freed_after_deadline_is_not_kept``,
``test_lock_got_by_a_retry_after_the_deadline_is_given_back``,
``test_concurrent_ledger_mutations_lose_nothing``,
``test_python_holder_blocks_a_fileshare_none_open``,
``test_fileshare_none_holder_blocks_python`` and
``test_non_contention_lock_error_is_raised``. The sweep's own PowerShell writer
(``Update-InflightLedger``) is not on develop yet; it arrives with PR #761 together with its test
``tests/test_executor_inflight_lock.py::test_python_holder_blocks_the_sweep_writer``.
"""

from __future__ import annotations

import errno
import os
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import IO

LOCK_FILENAME = "conductor-inflight.lock"


# What the non-blocking lock calls report when another holder has the lock: msvcrt.locking gives
# EACCES or EDEADLOCK, flock gives EWOULDBLOCK (== EAGAIN on Linux) and EACCES on some systems.
_CONTENTION_ERRNOS = frozenset(
    {errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, getattr(errno, "EDEADLOCK", errno.EDEADLK)}
)


class InflightLockTimeoutError(TimeoutError):
    """The writer lock was not acquired in time; nothing was written."""


def _try_lock(fh: IO[bytes]) -> bool:
    if sys.platform == "win32":
        import msvcrt

        try:
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in _CONTENTION_ERRNOS:
                return False
            raise
        return True
    else:
        import fcntl

        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in _CONTENTION_ERRNOS:
                return False
            raise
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
    first = True
    while True:
        if not first and time.monotonic() >= deadline:
            raise InflightLockTimeoutError(f"{path}: writer lock not acquired in {timeout_s}s")
        first_attempt, first = first, False
        fh: IO[bytes] | None = None
        try:
            fh = open(path, "a+b")  # noqa: SIM115 - held for the whole block
        except PermissionError:
            fh = None  # a PS FileShare.None holder
        if fh is not None:
            fh.seek(0)
            try:
                locked = _try_lock(fh)
            except BaseException:
                fh.close()
                raise
            if locked:
                if first_attempt or time.monotonic() < deadline:
                    break
                # Got by a retry that finished after the deadline: give it back (objection 2).
                try:
                    _unlock(fh)
                finally:
                    fh.close()
                raise InflightLockTimeoutError(f"{path}: writer lock not acquired in {timeout_s}s")
            fh.close()
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise InflightLockTimeoutError(f"{path}: writer lock not acquired in {timeout_s}s")
        time.sleep(min(0.02, remaining))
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
