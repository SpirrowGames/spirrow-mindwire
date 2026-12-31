"""A bounded-wait cross-process lock on a side file, for shared state files under the data dir.

Thread: T-adr23-unit5-parallel-dispatch-configurable-n, PR-A0 (Bohr v11 msg-15417 §1, v13
msg-15422 §3, v14 msg-15424). Until unit 5 the sweep ran one conductor at a time, so a shared
``load -> modify -> save`` under ``<data_dir>/state`` never had two writers at once. With several
conductors in flight that window is real, and this module is what closes it.

The lock is :class:`~spirrow_mindwire.stall_ledger.lock.LedgerLock` (``msvcrt.locking`` on
Windows, ``fcntl.flock`` on POSIX) on a side file ``<name>.lock`` that is never deleted and never
replaced, so a save by ``os.replace`` of the data file cannot drop it. The OS releases it when the
holder dies. The wait is bounded; a lock not taken in time raises :class:`FileLockTimeoutError`,
an :class:`OSError`, so every caller handles it exactly like the failed write it already handles
(v13 §3: never write without the lock; otherwise follow the caller's existing failure contract).

The bounded-wait helpers were first written for the turn ledger
(:mod:`spirrow_mindwire.secretary_shadow.turn_ledger`, which re-exports them under their old
names) and are pinned by ``tests/test_secretary_shadow_turn_ledger.py``.
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Protocol

from ..stall_ledger.lock import LedgerLock

__all__ = [
    "APPEND_LOCK_WAIT_S",
    "LOCK_POLL_S",
    "FileLockTimeoutError",
    "acquire_within",
    "check_lock_wait_s",
    "held_lock",
    "lock_path_for",
]

LOCK_POLL_S = 0.01

#: Bound on waiting for the side lock of a shared append-only log (PR-A0 A0b, v13 msg-15422 §2).
APPEND_LOCK_WAIT_S = 2.0


class FileLockTimeoutError(OSError):
    """The lock was not taken within the wait; handled as a failed write."""


class _Lock(Protocol):
    def acquire(self, payload: dict[str, Any]) -> bool: ...


def lock_path_for(path: Path) -> Path:
    """The side lock file of a data file: ``<name>.lock`` next to it."""
    return path.with_name(path.name + ".lock")


def check_lock_wait_s(lock_wait_s: float) -> float:
    """``lock_wait_s`` must be a finite number >= 0: NaN or infinity would make the wait unbounded
    (``tests/test_secretary_shadow_turn_ledger.py::test_lock_wait_must_be_finite_and_nonnegative``).
    """
    if isinstance(lock_wait_s, bool) or not isinstance(lock_wait_s, int | float):
        raise ValueError(f"lock_wait_s must be a number, not {lock_wait_s!r}")
    if not math.isfinite(lock_wait_s) or lock_wait_s < 0:
        raise ValueError(f"lock_wait_s must be finite and >= 0, not {lock_wait_s!r}")
    return float(lock_wait_s)


def acquire_within(
    lock: _Lock,
    lock_wait_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Take ``lock`` or raise :class:`FileLockTimeoutError` once ``lock_wait_s`` has passed.

    The first attempt is immediate. Each later attempt sleeps at most the budget left and is
    made only if the clock, read after that sleep, is still before the deadline; so no attempt
    starts at or after the deadline
    (``tests/test_secretary_shadow_turn_ledger.py::test_no_lock_attempt_after_the_deadline``).
    """
    payload = {"pid": os.getpid()}
    deadline = clock() + lock_wait_s
    if lock.acquire(payload):
        return
    while True:
        remaining = deadline - clock()
        if remaining <= 0:
            break
        sleep(min(LOCK_POLL_S, remaining))
        if clock() >= deadline:
            break
        if lock.acquire(payload):
            return
    raise FileLockTimeoutError(f"lock not taken within {lock_wait_s:g}s")


@contextmanager
def held_lock(path: Path, lock_wait_s: float) -> Iterator[None]:
    """Hold the side lock of ``path`` for the body, or raise :class:`FileLockTimeoutError`.

    Take it BEFORE the load and leave the body only after the save, so no other holder can save
    between the two (``tests/test_file_lock.py::test_two_processes_keep_both_updates``).
    """
    lock = LedgerLock(lock_path_for(path))
    acquire_within(lock, check_lock_wait_s(lock_wait_s))
    try:
        yield
    finally:
        lock.release()
