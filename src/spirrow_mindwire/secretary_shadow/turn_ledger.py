"""R-turn — the conductor's observation ledger of launches and posts (secretary shadow, stage S).

Design: Bohr msg-12851 §1 (R-turn), msg-12853 §1 (``epoch`` / ``seq`` / ``gap``), msg-12855 §1-2
(R-stop end boundary, ``launch_attempt`` / ``launch_result``), msg-12857 §1 and msg-12859 §1-2
(``post_begin`` / ``post_done`` / ``post_attempt_id``), msg-12861 §1 (``attempt_no`` /
``turn_epoch``). Einstein's go: the reply to msg-12861.

One append-only JSONL file, ``<data_dir>/state/turn_ledger.jsonl``. Every row carries

* ``epoch`` — a fresh id per :class:`TurnLedger` (one per conductor process), and
* ``seq`` — a number that increases by one per row inside that epoch, taken from memory
  **before** the write, so a failed write leaves a hole an evaluator can see
  (``tests/test_secretary_shadow_turn_ledger.py::test_failed_write_leaves_a_seq_hole``).

Row kinds (:class:`RowKind`):

* ``launch_attempt`` / ``launch_result`` — written before and after a turn is started; the
  result is ``ok`` or ``failed``. Paired by ``turn_id``.
* ``post_begin`` / ``post_done`` — written just before the conductor posts into a thread and once
  the post exists. ``post_attempt_id`` is the ``[epoch, seq]`` of the ``post_begin`` row.
  ``post_done`` of a turn's output also carries ``attempt_no`` (counted in memory per logical
  post, whether or not the ledger write of an earlier attempt succeeded) and ``turn_epoch``.
* ``gap`` — after one or more failed writes, the next successful write is preceded by one row
  naming the lost seqs as inclusive ``lost_seq_ranges`` (at most ``GAP_RANGES_MAX`` of them, the
  earliest; ``omitted_ranges`` counts the rest, so the row stays bounded however the failures
  are interleaved). Diagnostic only: the evaluator never
  uses it to decide completeness (msg-12855 §1, Obj-7-8).

Writing is observation, never gating: a failed write is logged at WARNING and the caller goes on
exactly as it would without the ledger
(``tests/test_secretary_shadow_turn_ledger.py::test_write_failure_never_raises``).

Cross-process serialization (msg-13409 §3.1, kept by msg-13411 §1): every conductor run is its
own process with its own epoch, and all of them append to the same file (msg-13061 §1). The
default file writer therefore holds an OS lock on the side file ``turn_ledger.jsonl.lock``
(:class:`~spirrow_mindwire.stall_ledger.lock.LedgerLock`, never deleted, released by the OS when
the holder dies) around each open-append-close. Two processes appending at once keep every row
and each epoch's seqs stay contiguous in file order
(``tests/test_secretary_shadow_turn_ledger.py::test_concurrent_processes_lose_no_row``). The
wait is bounded by ``lock_wait_s`` (finite and >= 0; no retry once the clock reads past it); a
lock not taken in time is a failed write like any other: the seq becomes a hole, a ``gap`` row
follows, and the caller is not raised into
(``tests/test_secretary_shadow_turn_ledger.py::test_lock_timeout_is_a_failed_write``).
The lock covers the ledger write only; it does not order the conductor's own work.

Save before launch (msg-13432 §1-3, msg-13435 §1, Einstein's go msg-13433 / round 18): the
dispatcher starts a role turn only once its ``launch_attempt`` row is known to be on disk.
:meth:`TurnLedger.launch_attempt_saved` returns ``True`` only when the lock was taken and the
write and the close both finished for **that** row; no exception, an advanced seq or a later
``gap`` row are not taken as proof
(``tests/test_secretary_shadow_turn_ledger.py::test_launch_attempt_saved_false_on_every_failure_point``).
Both entries share one append path, so a failed seq of the checked entry is a hole with a
``gap`` row exactly as for any other row
(``tests/test_secretary_shadow_turn_ledger.py::test_unsaved_launch_attempt_is_a_hole_with_a_gap``).
Every row carries ``launch_gate_v`` (:data:`LAUNCH_GATE_V`): an epoch written before the rule
existed has no such field, and an evaluator must not take it for one that followed the rule
(msg-13432 §3). It is on every row rather than only the first one, because the first row of an
epoch is exactly the one a failed write can lose.
"""

from __future__ import annotations

import json
import logging
import math
import os
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

from ..stall_ledger.lock import LedgerLock

__all__ = [
    "LAUNCH_GATE_V",
    "LOCK_WAIT_S",
    "TURN_LEDGER_FILENAME",
    "LaunchOutcome",
    "LedgerLockTimeoutError",
    "LedgerSnapshot",
    "PostAttempt",
    "RowKind",
    "TurnLedger",
    "lock_path_for",
    "read_turn_ledger",
]

_log = logging.getLogger(__name__)

TURN_LEDGER_FILENAME = "turn_ledger.jsonl"
GAP_RANGES_MAX = 32
#: Upper bound on waiting for the cross-process append lock, in seconds.
LOCK_WAIT_S = 2.0
_LOCK_POLL_S = 0.01
#: Version of the save-before-launch rule the writing process followed (msg-13432 §3).
LAUNCH_GATE_V = 1


class LedgerLockTimeoutError(OSError):
    """The append lock was not taken within ``lock_wait_s``; handled as a failed write."""


class RowKind(StrEnum):
    LAUNCH_ATTEMPT = "launch_attempt"
    LAUNCH_RESULT = "launch_result"
    POST_BEGIN = "post_begin"
    POST_DONE = "post_done"
    GAP = "gap"


class LaunchOutcome(StrEnum):
    OK = "ok"
    FAILED = "failed"


@dataclass(frozen=True)
class LedgerSnapshot:
    """The end boundary R-stop records when a stop is observed (msg-12855 §1).

    ``max_seq`` is the largest seq **assigned** so far (in memory, written or not); ``-1`` when
    none was. ``unwritten_pending`` is true while a failed write has not yet been covered by a
    written ``gap`` row.
    """

    epoch: str
    max_seq: int
    unwritten_pending: bool


@dataclass(frozen=True)
class PostAttempt:
    """What :meth:`TurnLedger.post_begin` hands back so ``post_done`` can name the same attempt."""

    epoch: str
    seq: int
    attempt_no: int
    logical_key: str

    @property
    def post_attempt_id(self) -> list[Any]:
        return [self.epoch, self.seq]


Writer = Callable[[str], None]


def lock_path_for(path: Path) -> Path:
    """The side lock file of a ledger file: ``<name>.lock`` next to it."""
    return path.with_name(path.name + ".lock")


class _Lock(Protocol):
    def acquire(self, payload: dict[str, Any]) -> bool: ...


def _check_lock_wait_s(lock_wait_s: float) -> float:
    """``lock_wait_s`` must be a finite number >= 0: NaN or infinity would make the wait unbounded
    (``tests/test_secretary_shadow_turn_ledger.py::test_lock_wait_must_be_finite_and_nonnegative``).
    """
    if isinstance(lock_wait_s, bool) or not isinstance(lock_wait_s, int | float):
        raise ValueError(f"lock_wait_s must be a number, not {lock_wait_s!r}")
    if not math.isfinite(lock_wait_s) or lock_wait_s < 0:
        raise ValueError(f"lock_wait_s must be finite and >= 0, not {lock_wait_s!r}")
    return float(lock_wait_s)


def _acquire_within(
    lock: _Lock,
    lock_wait_s: float,
    *,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Take ``lock`` or raise :class:`LedgerLockTimeoutError` once ``lock_wait_s`` has passed.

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
        sleep(min(_LOCK_POLL_S, remaining))
        if clock() >= deadline:
            break
        if lock.acquire(payload):
            return
    raise LedgerLockTimeoutError(f"append lock not taken within {lock_wait_s:g}s")


def _file_writer(path: Path, lock_wait_s: float) -> Writer:
    lock_wait_s = _check_lock_wait_s(lock_wait_s)
    lock_path = lock_path_for(path)

    def write(line: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        lock = LedgerLock(lock_path)
        _acquire_within(lock, lock_wait_s)
        try:
            with path.open("a", encoding="utf-8") as fh:
                fh.write(line + "\n")
        finally:
            lock.release()

    return write


class TurnLedger:
    """Appends R-turn rows for one conductor process (one ``epoch``).

    ``writer`` is injectable for tests; by default rows go to ``path`` under the cross-process
    append lock, waiting at most ``lock_wait_s`` for it.
    """

    def __init__(
        self,
        path: Path | None = None,
        *,
        writer: Writer | None = None,
        epoch: str | None = None,
        lock_wait_s: float = LOCK_WAIT_S,
    ) -> None:
        lock_wait_s = _check_lock_wait_s(lock_wait_s)
        if writer is None:
            if path is None:
                raise ValueError("TurnLedger needs a path or a writer")
            writer = _file_writer(path, lock_wait_s)
        self._write = writer
        self.epoch = epoch or uuid.uuid4().hex
        self._lock = threading.Lock()
        self._next_seq = 0
        self._lost: list[list[int]] = []  # at most GAP_RANGES_MAX ranges, the earliest
        self._omitted_ranges = 0  # separated ranges beyond the cap: counted, not kept
        self._last_lost: int | None = None
        self._lost_count = 0
        self._attempts: dict[str, int] = {}

    # -- boundary ---------------------------------------------------------------------------

    def snapshot(self) -> LedgerSnapshot:
        with self._lock:
            return LedgerSnapshot(
                epoch=self.epoch,
                max_seq=self._next_seq - 1,
                unwritten_pending=bool(self._lost),
            )

    # -- rows -------------------------------------------------------------------------------

    def _append_locked(self, kind: RowKind, fields: dict[str, Any]) -> tuple[int, bool]:
        """Write one row; return its seq and whether the writer returned normally for it."""
        seq = self._next_seq
        self._next_seq += 1
        row = {
            "kind": str(kind),
            "epoch": self.epoch,
            "seq": seq,
            "launch_gate_v": LAUNCH_GATE_V,
            **fields,
        }
        try:
            self._write(json.dumps(row, ensure_ascii=False, sort_keys=True))
        except Exception as exc:  # observation never gates: swallow and remember the hole
            _log.warning("turn ledger: write of %s seq=%d failed: %s", kind, seq, exc)
            self._note_lost(seq)
            return seq, False
        return seq, True

    def _note_lost(self, seq: int) -> None:
        """Keep lost seqs as inclusive ``[first, last]`` ranges.

        A run of consecutive failures (a disk-full spell, where every gap row fails too) stays
        one range, so the bookkeeping does not grow per failure (PR #719 review, advisory 8).
        Only the earliest ``GAP_RANGES_MAX`` ranges are kept; a later separated range only bumps
        ``_omitted_ranges``, so memory stays bounded too (PR #719 round 3 advisory).
        """
        self._lost_count += 1
        contiguous = self._last_lost is not None and self._last_lost == seq - 1
        self._last_lost = seq
        if contiguous:
            if not self._omitted_ranges:
                self._lost[-1][1] = seq
            return
        if len(self._lost) < GAP_RANGES_MAX:
            self._lost.append([seq, seq])
        else:
            self._omitted_ranges += 1

    def _append(self, kind: RowKind, fields: dict[str, Any]) -> int:
        return self._append_checked(kind, fields)[0]

    def _append_checked(self, kind: RowKind, fields: dict[str, Any]) -> tuple[int, bool]:
        """The one append path: a pending ``gap`` row first, then the row itself.

        The returned flag is about the row itself only, never about the ``gap`` row before it.
        """
        with self._lock:
            if self._lost and kind is not RowKind.GAP:
                ranges = [list(r) for r in self._lost]
                before = self._lost_count
                self._append_locked(
                    RowKind.GAP,
                    {
                        "lost_seq_ranges": ranges,
                        "omitted_ranges": self._omitted_ranges,
                        "reason": "write_failed",
                    },
                )
                if self._lost_count == before:  # the gap row itself was written
                    self._lost = []
                    self._omitted_ranges = 0
                    self._last_lost = None
            return self._append_locked(kind, fields)

    def launch_attempt(self, *, project: str, thread: str, turn_id: str, role: str) -> int:
        return self.launch_attempt_checked(
            project=project, thread=thread, turn_id=turn_id, role=role
        )[0]

    def launch_attempt_checked(
        self, *, project: str, thread: str, turn_id: str, role: str
    ) -> tuple[int, bool]:
        """Append the ``launch_attempt`` row; return its seq and whether it was saved."""
        return self._append_checked(
            RowKind.LAUNCH_ATTEMPT,
            {"project": project, "thread": thread, "turn_id": turn_id, "role": role},
        )

    def launch_attempt_saved(self, *, project: str, thread: str, turn_id: str, role: str) -> bool:
        """``True`` only when this ``launch_attempt`` row was written and closed (msg-13432 §2)."""
        return self.launch_attempt_checked(
            project=project, thread=thread, turn_id=turn_id, role=role
        )[1]

    def stop_write_failed(self, *, project: str, thread: str, stop_reason: str) -> bool:
        """A diagnostic ``gap`` row saying an R-stop row was not written (msg-13471 §2.3).

        ``lost_seq_ranges`` is empty: the lost row is in the stop ledger, not in R-turn. The row is
        auxiliary — a stop without its R-stop row is undeterminable whether or not this row lands
        (Obj-19-1). Returns whether it was written; never raises
        (``tests/test_secretary_shadow_stop_ledger.py::test_both_writes_failing_never_raises``).
        """
        return self._append_checked(
            RowKind.GAP,
            {
                "lost_seq_ranges": [],
                "omitted_ranges": 0,
                "reason": "stop_write_failed",
                "project": project,
                "thread": thread,
                "stop_reason": stop_reason,
            },
        )[1]

    def launch_result(
        self, *, project: str, thread: str, turn_id: str, role: str, outcome: LaunchOutcome
    ) -> int:
        return self._append(
            RowKind.LAUNCH_RESULT,
            {
                "project": project,
                "thread": thread,
                "turn_id": turn_id,
                "role": role,
                "outcome": str(outcome),
            },
        )

    def post_begin(
        self,
        *,
        project: str,
        thread: str,
        post_kind: str,
        turn_id: str | None = None,
        relay_target: str | None = None,
    ) -> PostAttempt:
        """Record the start of one post attempt.

        The logical post is ``turn_id`` for a turn's output and ``relay_target`` for a relay;
        ``attempt_no`` counts attempts of that logical post in memory, so a retry is counted even
        when the earlier attempt's row was never written (msg-12861 §1, Obj-10-1;
        ``tests/test_secretary_shadow_turn_ledger.py::test_attempt_no_counts_unwritten_attempts``).
        """
        if (turn_id is None) == (relay_target is None):
            raise ValueError("post_begin needs exactly one of turn_id / relay_target")
        logical_key = f"turn:{turn_id}" if turn_id is not None else f"relay:{relay_target}"
        with self._lock:
            attempt_no = self._attempts.get(logical_key, 0) + 1
            self._attempts[logical_key] = attempt_no
        fields: dict[str, Any] = {"project": project, "thread": thread, "post_kind": post_kind}
        if turn_id is not None:
            fields["turn_id"] = turn_id
        else:
            fields["relay_target"] = relay_target
        seq = self._append(RowKind.POST_BEGIN, fields)
        return PostAttempt(
            epoch=self.epoch, seq=seq, attempt_no=attempt_no, logical_key=logical_key
        )

    def post_done(
        self,
        attempt: PostAttempt,
        *,
        project: str,
        thread: str,
        msg_id: str,
        turn_epoch: str | None = None,
    ) -> int:
        fields: dict[str, Any] = {
            "project": project,
            "thread": thread,
            "msg_id": msg_id,
            "post_attempt_id": attempt.post_attempt_id,
            "attempt_no": attempt.attempt_no,
        }
        if turn_epoch is not None:
            fields["turn_epoch"] = turn_epoch
        return self._append(RowKind.POST_DONE, fields)


def read_turn_ledger(path: Path) -> tuple[list[dict[str, Any]], int]:
    """Rows in file order and the count of lines that were not JSON objects with epoch/seq.

    The file is read as bytes and split on ``\\n`` only, and each physical line is decoded on its
    own. So a raw U+2028 / U+2029 inside a JSON string stays inside its row
    (``tests/test_secretary_shadow_turn_ledger.py::test_unicode_line_separators_round_trip``),
    and a torn multibyte write costs only its own line
    (``tests/test_secretary_shadow_turn_ledger.py::test_torn_utf8_line_costs_only_that_line``).
    """
    rows: list[dict[str, Any]] = []
    malformed = 0
    try:
        data = path.read_bytes()
    except FileNotFoundError:
        return rows, 0
    for raw in data.split(b"\n"):
        raw = raw.rstrip(b"\r")
        if not raw.strip():
            continue
        try:
            row = json.loads(raw.decode("utf-8"))
        except ValueError:  # UnicodeDecodeError is a ValueError
            malformed += 1
            continue
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("epoch"), str)
            or not isinstance(row.get("seq"), int)
            or isinstance(row.get("seq"), bool)
        ):
            malformed += 1
            continue
        rows.append(row)
    return rows, malformed
