"""Posting table for a composer-v4 refer-back (PR-A of the remaining v4 work).

Thread T-decision-composer-prompt-v4-question-etiquette, design rev.10 §3
(msg-12890) with the ``sending`` definition of rev.11 (msg-12892). The rows R1-R5
(state ``reserved``) and S1-S3 (state ``sending``) are evaluated top to bottom and the
first matching row decides. The deadline is a single one: three ticks after the
reservation was created (rev.9 §3, msg-12888).

This module is the pure posting table: it decides transitions and nothing else. It
does not store reservations, take locks, post, or read a thread; the runner (PR-B)
and the wrapper (PR-C) will supply those.

``sending`` means the reservation's single right to send has been used up: the post
API may or may not have been called (rev.11). In the table, ``reserved`` becomes
``sending`` only through R4, and no row leads from ``sending`` back to ``reserved``,
so a driver calls the post API at most once per reservation if it (a) claims R4
exclusively, so that of two workers that read the same ``reserved`` snapshot only
one may commit and act on its R4 result, (b) persists ``sending`` durably before
calling the API, and (c) calls it only on the R4 transition it alone committed.
The table cannot give (a)-(c); they are the driver's (PR #762 gate round 3,
advisory 1). The table
half of that is pinned by
``tests/test_refer_back.py::test_sending_is_entered_once_and_never_left_for_reserved``.

PR #762 gate round 2 (Obj-2-1 to Obj-2-4, fix_cut): the filesystem store, its
per-reservation lock and the ``advance`` driver were removed from this PR. Durable
replacement on Windows, lock-error handling, posting outside the lock and a real
concurrency test are the persistent driver's contract and are left to the driver's
own PR (PR-B). Nothing in ``src/`` or ``deploy/`` calls this table yet.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import StrEnum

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
    project: str | None = None
    """The thread's project; with ``thread_id`` and ``origin_head`` it keys the
    reservation's recovery record (PR-C rev.5 (i), msg-14333)."""
    thread_id: str | None = None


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
    before the caller calls the post API. A terminal reservation is returned unchanged
    (pinned by
    ``tests/test_refer_back.py::test_late_post_after_unconfirmed_neither_resends_nor_rereserves``).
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
    "decide",
    "may_reserve",
    "outcome",
]
