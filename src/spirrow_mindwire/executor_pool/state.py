"""The Conductor's local executor state and the two park timers (ADR-2026-10-09-23 §2.1, §2.2).

Per thread the Conductor keeps ``no_match_since``, ``offline_since``, ``stranded_sha`` /
``stranded_on`` and ``last_executor`` — state only the one central Conductor reads and writes, so
it lives in a local JSON file, not in Magickit (§2.2).

:func:`advance_timers` is the only place a :class:`~.select.Wait` turns into a park:

* ``no_version_match`` sets ``no_match_since`` when empty and parks only once
  ``now - no_match_since`` exceeds ``version_match_park_after_s`` (§2.1 D11);
* ``offline`` / ``remote_disabled`` do the same with ``offline_since`` and
  ``offline_park_after_s`` (design v1 §3, v2 §2);
* every other outcome — ``busy`` included — clears both timers: a reset, never an accumulated
  interval (§2.1: "区間の累積や一時停止はしない。リセットだけである").
"""

from __future__ import annotations

import json
import os
from collections.abc import Mapping
from contextlib import AbstractContextManager
from dataclasses import asdict, dataclass, replace
from pathlib import Path

from ..filesystem.file_lock import held_lock
from .select import Dispatch, Outcome, Park, Wait

STATE_FILENAME = "executor-pool-state.json"
#: Upper bound on waiting for the state file's cross-process lock, in seconds.
STATE_LOCK_WAIT_S = 2.0
STATE_VERSION = 1


@dataclass(frozen=True)
class ThreadExecState:
    no_match_since: float | None = None
    offline_since: float | None = None
    stranded_sha: str | None = None
    stranded_on: str | None = None
    last_executor: str | None = None


@dataclass(frozen=True)
class TimerPark:
    """A park decided by a timer; ``reason`` is the stop reason shown to the reader."""

    code: str
    reason: str


def advance_timers(
    entry: ThreadExecState,
    outcome: Outcome,
    *,
    now: float,
    offline_park_after_s: float | None,
    version_match_park_after_s: float | None,
) -> tuple[ThreadExecState, TimerPark | None]:
    """Next state for the thread, and the park the timers decide (if any).

    Pinned by ``tests/test_executor_pool_state.py``.
    """
    if isinstance(outcome, Dispatch):
        return (
            replace(
                entry,
                no_match_since=None,
                offline_since=None,
                last_executor=outcome.executor.name,
            ),
            None,
        )
    if isinstance(outcome, Park):
        return replace(entry, no_match_since=None, offline_since=None), None
    assert isinstance(outcome, Wait)
    if outcome.reason == "no_version_match":
        limit = _required(version_match_park_after_s, "version_match_park_after_s")
        since = entry.no_match_since if entry.no_match_since is not None else now
        nxt = replace(entry, no_match_since=since, offline_since=None)
        if now - since > limit:
            return nxt, TimerPark(code="executor.version_mismatch", reason=outcome.detail)
        return nxt, None
    if outcome.reason in ("offline", "remote_disabled"):
        limit = _required(offline_park_after_s, "offline_park_after_s")
        since = entry.offline_since if entry.offline_since is not None else now
        nxt = replace(entry, offline_since=since, no_match_since=None)
        if now - since > limit:
            code = "executor.offline" if outcome.reason == "offline" else "executor.remote_disabled"
            return nxt, TimerPark(code=code, reason=outcome.detail)
        return nxt, None
    # busy: an ordinary resource wait — some executor can take the turn, just not this tick.
    return replace(entry, no_match_since=None, offline_since=None), None


def _required(value: float | None, name: str) -> float:
    if value is None:
        # Only an explicit ledger produces this wait, and MindwireSettings refuses an explicit
        # ledger without the [executor_pool] numbers — reaching here is a wiring fault.
        raise ValueError(f"[executor_pool].{name} is required for this wait")
    return value


class ExecutorStateStore:
    """``<state_dir>/executor-pool-state.json`` — whole-file JSON, saved atomically.

    A missing file is the empty state. An unreadable or wrong-version file raises: the Conductor
    must not guess timers or a stranded commit it cannot read.
    """

    def __init__(self, state_dir: Path, *, lock_wait_s: float = STATE_LOCK_WAIT_S) -> None:
        self.path = state_dir / STATE_FILENAME
        self.lock_wait_s = lock_wait_s

    def locked(self) -> AbstractContextManager[None]:
        """Hold the store's side lock (``executor-pool-state.json.lock``) from load to save.

        Several conductors in flight share this one file (unit 5, PR-A0), so a caller that loads,
        changes and saves holds this around all three. Not taken in time: raises
        :class:`~spirrow_mindwire.filesystem.file_lock.FileLockTimeoutError`, an ``OSError``, the
        same failure a save already raises; nothing is written
        (``tests/test_file_lock.py::test_executor_state_lock_timeout_saves_nothing``).
        """
        return held_lock(self.path, self.lock_wait_s)

    def load(self) -> dict[str, ThreadExecState]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != STATE_VERSION:
            raise ValueError(f"{self.path}: unsupported executor state (version != 1)")
        threads = data.get("threads", {})
        if not isinstance(threads, dict):
            raise ValueError(f"{self.path}: 'threads' is not an object")
        return {tid: ThreadExecState(**fields) for tid, fields in threads.items()}

    def save(self, threads: Mapping[str, ThreadExecState]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {
            "version": STATE_VERSION,
            "threads": {
                tid: asdict(st) for tid, st in sorted(threads.items()) if st != ThreadExecState()
            },
        }
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)
