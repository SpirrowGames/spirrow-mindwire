"""Posting table for a composer-v4 refer-back (PR-A of the remaining v4 work).

Thread T-decision-composer-prompt-v4-question-etiquette, design rev.10 §3
(msg-12890) with the ``sending`` definition of rev.11 (msg-12892). The rows R1-R5
(state ``reserved``) and S1-S3 (state ``sending``) are evaluated top to bottom and the
first matching row decides. The deadline is a single one: three ticks after the
reservation was created (rev.9 §3, msg-12888).

This module decides transitions and drives one reservation through them. It does not
know how to post or how to read a thread: both are injected, so the runner (PR-B)
and the wrapper (PR-C) supply them.

``sending`` means the reservation's single right to send has been used up: the post
API may or may not have been called (rev.11). The ``sending`` state is persisted
before the API is called, and ``sending`` never calls the API again, so one
reservation calls the post API at most once. Pinned by
``tests/test_refer_back.py::test_post_api_is_called_at_most_once_per_reservation``.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sys
import tempfile
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict, dataclass, replace
from enum import StrEnum
from pathlib import Path

from spirrow_mindwire.decision_request.recovery_contract import (
    RecoveryClass,
    ReferPostFailedDetail,
)

DEADLINE_TICKS = 3
"""The one deadline: three ticks from the reservation's creation (rev.9 §3)."""


class PostState(StrEnum):
    RESERVED = "reserved"
    SENDING = "sending"
    CONFIRMED = "confirmed"
    SUPERSEDED = "superseded"
    RELEASED = "released"
    UNCONFIRMED = "unconfirmed"


NON_TERMINAL = frozenset({PostState.RESERVED, PostState.SENDING})


class ReleaseReason(StrEnum):
    INELIGIBLE = "ineligible"
    SEND_FAILED = "send_failed"


class Lookup(StrEnum):
    """Result of looking for the refer-back post R in the thread (rev.10 §3)."""

    FOUND = "found"
    NOT_FOUND = "not_found"
    UNKNOWN = "unknown"


@dataclass(frozen=True)
class Reservation:
    reservation_id: str
    origin_head: str
    created_tick: int
    state: PostState = PostState.RESERVED
    passed_sending: bool = False
    release_reason: str | None = None
    row: str | None = None


@dataclass(frozen=True)
class Observation:
    """What one tick could see. ``head`` is None when the head could not be read."""

    tick: int
    head: str | None
    eligible: bool
    lookup: Lookup = Lookup.UNKNOWN


@dataclass(frozen=True)
class Outcome:
    """The request-level consequence of a terminal transition (rev.10 §3 last column)."""

    slot_returned: bool
    posted: bool
    recovery: tuple[str, str] | None
    retry_compose: bool


def _deadline_reached(res: Reservation, tick: int) -> bool:
    return tick - res.created_tick >= DEADLINE_TICKS


def decide(res: Reservation, obs: Observation) -> Reservation:
    """Apply the first matching row of rev.10 §3 and return the new reservation.

    A ``reserved`` result of row R4 is returned as ``sending`` and must be persisted
    before the caller calls the post API; :func:`advance` does exactly that.
    """
    if res.state is PostState.RESERVED:
        if obs.head is not None and obs.head != res.origin_head:
            return replace(res, state=PostState.SUPERSEDED, row="R1")
        if obs.head is not None and not obs.eligible:
            return replace(
                res,
                state=PostState.RELEASED,
                release_reason=ReleaseReason.INELIGIBLE.value,
                row="R2",
            )
        if _deadline_reached(res, obs.tick):
            return replace(
                res,
                state=PostState.RELEASED,
                release_reason=ReleaseReason.SEND_FAILED.value,
                row="R3",
            )
        if obs.head is not None:
            return replace(res, state=PostState.SENDING, passed_sending=True, row="R4")
        return replace(res, row="R5")
    if res.state is PostState.SENDING:
        if obs.lookup is Lookup.FOUND:
            return replace(res, state=PostState.CONFIRMED, row="S1")
        if _deadline_reached(res, obs.tick):
            return replace(res, state=PostState.UNCONFIRMED, row="S2")
        return replace(res, row="S3")
    return res


def outcome(res: Reservation) -> Outcome | None:
    """The consequence of a terminal reservation; None while it is not terminal."""
    if res.state is PostState.CONFIRMED:
        return Outcome(slot_returned=False, posted=True, recovery=None, retry_compose=False)
    if res.state is PostState.SUPERSEDED:
        return Outcome(slot_returned=True, posted=False, recovery=None, retry_compose=False)
    if res.state is PostState.RELEASED:
        if res.release_reason == ReleaseReason.INELIGIBLE.value:
            return Outcome(slot_returned=True, posted=False, recovery=None, retry_compose=True)
        return Outcome(
            slot_returned=True,
            posted=False,
            recovery=(
                RecoveryClass.REFER_POST_FAILED.value,
                ReferPostFailedDetail.SEND_FAILED.value,
            ),
            retry_compose=False,
        )
    if res.state is PostState.UNCONFIRMED:
        return Outcome(
            slot_returned=False,
            posted=False,
            recovery=(
                RecoveryClass.REFER_POST_FAILED.value,
                ReferPostFailedDetail.POST_UNCONFIRMABLE.value,
            ),
            retry_compose=False,
        )
    return None


ORIGIN_BLOCKING = frozenset({PostState.CONFIRMED, PostState.UNCONFIRMED})
"""Terminals after which the same origin is never sent to again (rev.9 B37, msg-12888)."""


def may_reserve(origin_head: str, existing: Iterable[Reservation]) -> bool:
    """True when a new reservation for ``origin_head`` is allowed.

    Refused while a reservation for the origin is still open, and after one ended
    ``confirmed`` or ``unconfirmed``; ``released`` and ``superseded`` end only that
    reservation. Pinned by
    ``tests/test_refer_back.py::test_may_reserve_blocks_only_open_confirmed_unconfirmed``.
    """
    for res in existing:
        if res.origin_head != origin_head:
            continue
        if res.state in NON_TERMINAL or res.state in ORIGIN_BLOCKING:
            return False
    return True


_RESERVATION_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*")


def _fsync_dir(directory: Path) -> None:
    """Sync a directory entry where the OS allows it (POSIX). Windows cannot open a
    directory for fsync; there ``os.replace`` (MoveFileEx) is the commit point."""
    if sys.platform == "win32":
        return
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def _unlock(fd: int) -> None:
        fcntl.flock(fd, fcntl.LOCK_UN)


class ReservationStore:
    """One JSON file per reservation, replaced atomically on every write."""

    def __init__(self, directory: Path) -> None:
        self._dir = directory

    def _path(self, reservation_id: str) -> Path:
        # PR #762 gate round 1, Obj-1-3: one plain path component only. Pinned by
        # tests/test_refer_back.py::test_reservation_id_outside_the_store_is_refused.
        if not _RESERVATION_ID.fullmatch(reservation_id):
            raise ValueError(f"reservation id is not a plain name: {reservation_id!r}")
        return self._dir / f"{reservation_id}.json"

    def write(self, res: Reservation) -> None:
        """Write ``res`` durably: file data and the directory entry are synced.

        PR #762 gate round 1, Obj-1-2: the temporary file is fsynced before the
        replace and the directory after it, so a crash cannot bring back the
        previous state once ``write`` has returned. Any failure raises, and
        :func:`advance` then never calls ``post``.
        """
        path = self._path(res.reservation_id)
        created = not self._dir.exists()
        self._dir.mkdir(parents=True, exist_ok=True)
        if created:
            _fsync_dir(self._dir.parent)
        fd, tmp = tempfile.mkstemp(dir=self._dir, prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(asdict(res), fh, sort_keys=True)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise
        _fsync_dir(self._dir)

    @contextlib.contextmanager
    def lock(self, reservation_id: str) -> Iterator[bool]:
        """Try to take this reservation's tick lock without waiting; yield whether it is held.

        The lock is an OS file lock (``fcntl.flock`` / ``msvcrt.locking``) on
        ``<id>.lock``, so the OS drops it when the holding process dies and a crash
        never leaves the reservation locked for good. It serialises
        :func:`advance`'s read/decide/write/post across processes and across file
        handles in one process. Pinned by
        ``tests/test_refer_back.py::test_concurrent_advance_posts_once_and_keeps_sending``.
        """
        path = self._path(reservation_id).with_suffix(".lock")
        self._dir.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
        held = False
        try:
            held = _try_lock(fd)
            yield held
        finally:
            if held:
                _unlock(fd)
            os.close(fd)

    def read(self, reservation_id: str) -> Reservation | None:
        path = self._path(reservation_id)
        if not path.exists():
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
        data["state"] = PostState(data["state"])
        return Reservation(**data)


def advance(
    store: ReservationStore,
    reservation_id: str,
    obs: Observation,
    post: Callable[[], None],
) -> Reservation:
    """Run one tick for a stored reservation.

    On row R4 the ``sending`` state is written first and only then is ``post`` called,
    once. An exception from ``post`` is swallowed: a failed or lost response is
    handled by S2/S3 on later ticks, never by sending again (rev.10 §3).
    """
    with store.lock(reservation_id) as held:
        res = store.read(reservation_id)
        if res is None:
            raise KeyError(reservation_id)
        if not held or res.state not in NON_TERMINAL:
            # Another worker holds this reservation's tick: it alone may read, decide,
            # write and post, so this one changes nothing (PR #762 gate round 1, Obj-1-1).
            return res
        nxt = decide(res, obs)
        store.write(nxt)
        if res.state is PostState.RESERVED and nxt.state is PostState.SENDING:
            # The outcome is decided by S1-S3 on later ticks, never by the response.
            with contextlib.suppress(Exception):
                post()
        return nxt


__all__ = [
    "DEADLINE_TICKS",
    "NON_TERMINAL",
    "ORIGIN_BLOCKING",
    "Lookup",
    "Observation",
    "Outcome",
    "PostState",
    "ReleaseReason",
    "Reservation",
    "ReservationStore",
    "advance",
    "decide",
    "may_reserve",
    "outcome",
]
