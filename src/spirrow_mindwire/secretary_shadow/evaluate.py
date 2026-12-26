"""Offline evaluator for D-1 / D-2 (secretary shadow, stage S, PR-5b part 1).

Design: Bohr msg-12853 §1-2 (the search window runs from the original post to the observed
stop; (a) no implementer launch in R-turn, (b) no implementer post in the excerpt R-stop fixed;
the whole range must have been inspected, else undeterminable), msg-13890 §1 (the excerpt is the
one re-read made after the stop), msg-14251 (PR-5b scope: inputs that are missing make the type
``undeterminable``; R-stop is not extended). Einstein round 32 Obj-32-1: the absence of an
implementer post is only established when the inspected range is complete, every post in it has
a readable role, and the observation boundary is the stop post.

The verdict is fail-closed: anything this module cannot establish from the R-stop row and the
R-turn rows is ``undeterminable`` with a reason, and a failed re-read keeps its own reason
(``stop_read_failed``) apart from an incomplete one. Every outcome is pinned by a test in
``tests/test_secretary_shadow_evaluate.py``.

Nothing here reads message text: the R-stop row carries only ids, authors, roles and results.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .stop_ledger import STOP_ROW_V
from .turn_ledger import LedgerSnapshot
from .window import PostSource, Verdict, evaluate_window

__all__ = [
    "Outcome",
    "StopVerdict",
    "ThreadSide",
    "evaluate_stop",
    "thread_side",
]


class ThreadSide(StrEnum):
    """Half (b) of D-1/D-2: an implementer post between the origin and the stop post."""

    ABSENT = "absent"
    PRESENT = "present"
    UNDETERMINABLE = "undeterminable"


class Outcome(StrEnum):
    """The D-1/D-2 structural result for one stop."""

    #: Both halves hold: no implementer launch and no implementer post in the window.
    STRUCTURE_HOLDS = "structure_holds"
    #: An implementer was launched, or posted, in the window.
    STRUCTURE_FAILS = "structure_fails"
    #: A common-exclusion line was found up to the stop: never a candidate.
    EXCLUDED = "excluded"
    #: D-2 while the relay path is not shown retry-free (msg-12861 §1).
    REFERENCE_ONLY = "reference_only"
    UNDETERMINABLE = "undeterminable"


@dataclass(frozen=True)
class StopVerdict:
    outcome: Outcome
    reason: str
    window: str | None = None
    thread: str | None = None


def _undet(reason: str, **kw: str | None) -> StopVerdict:
    return StopVerdict(Outcome.UNDETERMINABLE, reason, **kw)


def thread_side(
    row: dict[str, Any],
    *,
    implementer_role: str = "implementer",
    roleless_authors: frozenset[str] = frozenset(),
) -> tuple[ThreadSide, str]:
    """Half (b): read the stop row's ``posts_after_origin`` under the completeness rules.

    * an observation reason (``stop_read_failed``, ``boundary_unknown``, ``order_unverified``,
      ``origin_changed``, ``observation_failed``) is passed through unchanged;
    * ``inspected.whole_thread`` must be ``True`` (``incomplete_range``);
    * with no stop post the boundary is the origin, so posts after it were never inspected: any
      ``after_stop_count`` other than ``0`` is ``unobserved_after_origin``;
    * every post must carry a string ``role``, or have no role and an ``author`` in
      ``roleless_authors`` — the caller's list of authors known to post without a role and never
      as the implementer (relays, the human). The default is empty, so a role-less post is
      ``role_unknown`` unless the caller names its author
      (``tests/test_secretary_shadow_evaluate.py::test_post_without_role_is_undeterminable``).
    """
    reason = row.get("observation_missing_reason")
    if reason is not None:
        return ThreadSide.UNDETERMINABLE, str(reason)
    inspected = row.get("inspected")
    if not isinstance(inspected, dict) or inspected.get("whole_thread") is not True:
        return ThreadSide.UNDETERMINABLE, "incomplete_range"
    posts = row.get("posts_after_origin")
    after = row.get("after_stop_count")
    if not isinstance(posts, list) or not isinstance(after, int) or isinstance(after, bool):
        return ThreadSide.UNDETERMINABLE, "observation_malformed"
    if row.get("stop_msg_id") is None and after != 0:
        return ThreadSide.UNDETERMINABLE, "unobserved_after_origin"
    for post in posts:
        if not isinstance(post, dict):
            return ThreadSide.UNDETERMINABLE, "observation_malformed"
        role = post.get("role")
        if role is None and post.get("author") in roleless_authors:
            continue
        if not isinstance(role, str):
            return ThreadSide.UNDETERMINABLE, "role_unknown"
    if any(post.get("role") == implementer_role for post in posts):
        return ThreadSide.PRESENT, "implementer_post"
    return ThreadSide.ABSENT, "no_implementer_post"


def evaluate_stop(
    row: dict[str, Any],
    turn_rows: Iterable[dict[str, Any]],
    *,
    source: PostSource,
    implementer_role: str = "implementer",
    roleless_authors: frozenset[str] = frozenset(),
    relay_retry_free: bool = False,
) -> StopVerdict:
    """The D-1 (``TURN_OUTPUT``) or D-2 (``RELAY``) structural verdict for one R-stop row."""
    if row.get("kind") != "stop" or row.get("stop_row_v") != STOP_ROW_V:
        return _undet("stop_row_v_unsupported")
    if row.get("origin_missing_reason") is not None or not isinstance(
        row.get("origin_msg_id"), str
    ):
        return _undet("origin_unavailable")
    epoch, max_seq, pending = row.get("epoch"), row.get("max_seq"), row.get("unwritten_pending")
    if (
        not isinstance(epoch, str)
        or not isinstance(max_seq, int)
        or isinstance(max_seq, bool)
        or not isinstance(pending, bool)
    ):
        return _undet("boundary_malformed")
    side, side_reason = thread_side(
        row, implementer_role=implementer_role, roleless_authors=roleless_authors
    )
    # The exclusion is read only from a complete observation: a ``false`` over an incomplete
    # range proves nothing (msg-12853 §1).
    if side is not ThreadSide.UNDETERMINABLE:
        hit = row.get("common_exclusion_hit")
        if hit is True:
            return StopVerdict(Outcome.EXCLUDED, "common_exclusion_hit", thread=str(side))
        if hit is not False:
            return _undet("exclusion_unknown", thread=str(side))
    window = evaluate_window(
        turn_rows,
        project=str(row.get("project")),
        thread=str(row.get("thread")),
        origin_msg_id=row["origin_msg_id"],
        source=source,
        boundary=LedgerSnapshot(epoch=epoch, max_seq=max_seq, unwritten_pending=pending),
        implementer_role=implementer_role,
        relay_retry_free=relay_retry_free,
    )
    kw = {"window": str(window.verdict), "thread": str(side)}
    # A launch or a post found is a failure whatever the other half says.
    if window.verdict is Verdict.LAUNCHED:
        return StopVerdict(Outcome.STRUCTURE_FAILS, window.reason, **kw)
    if side is ThreadSide.PRESENT:
        return StopVerdict(Outcome.STRUCTURE_FAILS, side_reason, **kw)
    if side is ThreadSide.UNDETERMINABLE:
        return _undet(side_reason, **kw)
    if window.verdict is Verdict.UNDETERMINABLE:
        return _undet(window.reason, **kw)
    if window.verdict is Verdict.REFERENCE_ONLY:
        return StopVerdict(Outcome.REFERENCE_ONLY, window.reason, **kw)
    return StopVerdict(Outcome.STRUCTURE_HOLDS, "no_launch_no_post", **kw)
