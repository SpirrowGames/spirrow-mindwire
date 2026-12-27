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
    #: The thread half's own reason, kept when another half decides the outcome.
    thread_reason: str | None = None


def _undet(reason: str, **kw: str | None) -> StopVerdict:
    return StopVerdict(Outcome.UNDETERMINABLE, reason, **kw)


def _incomplete(row: dict[str, Any]) -> str | None:
    """Why the observation does not cover the whole window, or ``None`` when it does.

    Completeness is a fact about the re-read alone, apart from whether each post's role can be
    read (PR #766 Obj-1-1): a complete observation is the condition for reading the common
    exclusion, and an unreadable role does not make it incomplete.
    """
    reason = row.get("observation_missing_reason")
    if reason is not None:
        return str(reason)
    inspected = row.get("inspected")
    if not isinstance(inspected, dict) or inspected.get("whole_thread") is not True:
        return "incomplete_range"
    posts = row.get("posts_after_origin")
    after = row.get("after_stop_count")
    if not isinstance(posts, list) or not isinstance(after, int) or isinstance(after, bool):
        return "observation_malformed"
    if not all(isinstance(post, dict) for post in posts):
        return "observation_malformed"
    if row.get("stop_msg_id") is None and after != 0:
        return "unobserved_after_origin"
    return None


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
    * on a complete observation, a post whose ``role`` is the implementer role is ``present``
      even when another post's role cannot be read: positive evidence is kept
      (``tests/test_secretary_shadow_evaluate.py::test_mixed_evidence_precedence``);
    * absence needs every post to carry a string ``role``, or have no role and a string
      ``author`` in ``roleless_authors`` — the caller's list of authors known to post without a
      role and never as the implementer (relays, the human). The default is empty, so a
      role-less post is ``role_unknown`` unless the caller names its author
      (``tests/test_secretary_shadow_evaluate.py::test_post_without_role_is_undeterminable``);
      an author that is not a string is ``role_unknown`` too
      (``tests/test_secretary_shadow_evaluate.py::test_non_string_author_is_role_unknown``).
    """
    incomplete = _incomplete(row)
    if incomplete is not None:
        return ThreadSide.UNDETERMINABLE, incomplete
    unknown = False
    for post in row["posts_after_origin"]:
        role = post.get("role")
        if role == implementer_role:
            return ThreadSide.PRESENT, "implementer_post"
        if isinstance(role, str):
            continue
        author = post.get("author")
        if role is None and isinstance(author, str) and author in roleless_authors:
            continue
        unknown = True
    if unknown:
        return ThreadSide.UNDETERMINABLE, "role_unknown"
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
    """The D-1 (``TURN_OUTPUT``) or D-2 (``RELAY``) structural verdict for one R-stop row.

    Precedence, each step pinned by
    ``tests/test_secretary_shadow_evaluate.py::test_mixed_evidence_precedence``:

    1. a known common exclusion on a complete observation is ``excluded``, whatever the roles
       or the launches say (an excluded stop is never a candidate);
    2. a launch, then an implementer post, is ``structure_fails``; with a launch the thread
       half's own reason (``stop_read_failed`` included) is kept in ``thread_reason``;
    3. otherwise an undeterminable half is ``undeterminable`` with that half's reason;
    4. ``reference_only`` for D-2 without a retry-free relay path, ``structure_holds`` only on
       an explicit ``not_launched`` window, and any other window verdict is undeterminable.
    """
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
    # range proves nothing (msg-12853 §1). Role readability does not enter (Obj-1-1).
    if _incomplete(row) is None:
        hit = row.get("common_exclusion_hit")
        if hit is True:
            return StopVerdict(
                Outcome.EXCLUDED,
                "common_exclusion_hit",
                thread=str(side),
                thread_reason=side_reason,
            )
        if hit is not False:
            return _undet("exclusion_unknown", thread=str(side), thread_reason=side_reason)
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
    kw = {"window": str(window.verdict), "thread": str(side), "thread_reason": side_reason}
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
    if window.verdict is Verdict.NOT_LAUNCHED:
        return StopVerdict(Outcome.STRUCTURE_HOLDS, "no_launch_no_post", **kw)
    # A window verdict this module does not know is never a success (Obj-1-5).
    return _undet("window_verdict_unhandled", **kw)
