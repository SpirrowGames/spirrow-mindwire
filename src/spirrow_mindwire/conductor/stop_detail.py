"""The ``detail`` token of a conductor stop, and what each detail does to the thread.

Thread: T-naysayer-go-to-implementer-stalls-without-stop-record (design v0.2 D1, Bohr msg-11624;
the ``human`` details and the notice table in v0.3, msg-11626; requirement 4b's two
``no_handoff_to_human`` details in msg-13034 §2; the ``claim_refused`` amendment A1 / A2 in
msg-13117 / msg-13119; all approved by Einstein).

A :class:`~.core.StopReason` says *which* stop a run made; several reasons cover more than one
cause, and the cause is what a reader of the record needs (``no_progress_to_human`` used to hide
"could not start" behind "started and said nothing" — the gap requirement 1 ran into). This module
is the one source of the closed set of details:

- :data:`DETAILS_BY_REASON` — the details each reason may carry. Every ``StopReason`` member has an
  entry and every detail belongs to exactly one reason
  (tests/test_stop_detail.py::test_every_reason_has_details and
  tests/test_stop_detail.py::test_every_detail_belongs_to_exactly_one_reason).
- :data:`NOTICE_POLICY` — the D3 row of each detail: what the stop does about telling a person.
  Every detail is in exactly one row
  (tests/test_stop_detail.py::test_notice_policy_covers_every_detail_once).
- :func:`resolve_stop_detail` — the rule ``Conductor._stop`` applies: a reason with one detail
  takes it without being told; a reason with more than one needs the caller to name it.

:class:`StopDetail` itself is defined in :mod:`.core` next to ``StopReason`` (the conductor names a
detail on its stop calls, and this module imports ``StopReason`` from there) and re-exported here.

PR-A (this module) is the receiving side only: the conductor decides a detail on every stop and
keeps it on :class:`~.core.ConductorOutcome`, but the ``conductor stopped:`` line does not carry
it yet — writing ``detail=`` on that line, and the new notices of the ``NEW_NOTICE`` row, are
PR-B (Einstein's boundary, msg-13115).
"""

from __future__ import annotations

from enum import StrEnum

from .core import StopDetail, StopReason

#: The details each reason may carry (msg-11624 D1, msg-11626, msg-13034 §2, msg-13117 A1).
DETAILS_BY_REASON: dict[StopReason, frozenset[StopDetail]] = {
    StopReason.HUMAN: frozenset(
        {
            StopDetail.EXPLICIT_HUMAN,
            StopDetail.GUARD_I_REDIRECT,
            StopDetail.SPAWN_GAVE_UP,
            StopDetail.RUN_TIMEOUT,
            StopDetail.LAUNCH_STAND_DOWN,
            StopDetail.DISPATCH_PARKED,
            StopDetail.ROUTING_STAND_DOWN,
            StopDetail.GATE_POST_TO_HUMAN,
            StopDetail.GATE_UNAVAILABLE,
            StopDetail.CONTINUE_CAP_UNPUSHED,
        }
    ),
    StopReason.NO_HANDOFF: frozenset({StopDetail.MISSING, StopDetail.MALFORMED}),
    StopReason.NO_PROGRESS: frozenset({StopDetail.DISPATCHED_SILENT}),
    StopReason.SETTLED: frozenset({StopDetail.SETTLED}),
    StopReason.CLAIM_REFUSED: frozenset({StopDetail.CLAIM_REFUSED}),
    StopReason.SELF_HANDOFF: frozenset({StopDetail.SELF_HANDOFF}),
    StopReason.STALLED: frozenset({StopDetail.STALLED}),
    StopReason.PREFLIGHT_REFUSED: frozenset({StopDetail.PREFLIGHT_REFUSED}),
    StopReason.ROUND_CAP: frozenset({StopDetail.ROUND_CAP}),
    StopReason.EMPTY: frozenset({StopDetail.EMPTY}),
    StopReason.HOLD: frozenset({StopDetail.HOLD}),
    StopReason.CI_WAIT: frozenset({StopDetail.CI_WAIT}),
    StopReason.RESUME_RETRY: frozenset({StopDetail.RESUME_RETRY}),
    StopReason.SLICE_END: frozenset({StopDetail.SLICE_END}),
    StopReason.BUDGET_YIELD: frozenset({StopDetail.BUDGET_YIELD}),
    StopReason.BUDGET_CUT: frozenset({StopDetail.BUDGET_CUT}),
    StopReason.MERGE_WAIT: frozenset({StopDetail.MERGE_WAIT}),
    StopReason.OPERATOR_WORK: frozenset({StopDetail.OPERATOR_WORK}),
    StopReason.ADAPTER_ERROR: frozenset({StopDetail.ADAPTER_ERROR}),
    StopReason.SUMMON_YIELD: frozenset({StopDetail.SUMMON_YIELD}),
    StopReason.PR_SETTLED: frozenset({StopDetail.PR_SETTLED}),
    StopReason.MALFORMED_HANDOFF: frozenset({StopDetail.MALFORMED_HANDOFF}),
    StopReason.UNSPAWNABLE_TARGET: frozenset({StopDetail.UNSPAWNABLE_TARGET}),
    StopReason.GO_GATE: frozenset({StopDetail.GO_GATE}),
}


class NoticePolicy(StrEnum):
    """The rows of the D3 table (msg-11626): what a stop does about telling a person."""

    #: PR-B posts a new notice ending ``NEXT: human`` when the head is still a ROLE handoff.
    NEW_NOTICE = "new_notice"
    #: Retried: posts nothing, the head stays; the stall watchdog bounds a head that repeats.
    RETRY_EVENT_ONLY = "retry_event_only"
    #: Already posts its own record; a post that does not land exits non-zero (quarantine).
    EXISTING_POST = "existing_post"
    #: The process fails (exit 1), which reaches quarantine and Discord.
    EXISTING_EXIT_NONZERO = "existing_exit_nonzero"
    #: The head itself says why; nothing is posted.
    HEAD_EXPLAINS = "head_explains"


_ROWS: dict[NoticePolicy, frozenset[StopDetail]] = {
    NoticePolicy.NEW_NOTICE: frozenset({StopDetail.DISPATCHED_SILENT, StopDetail.ROUND_CAP}),
    NoticePolicy.RETRY_EVENT_ONLY: frozenset(
        {
            StopDetail.HOLD,
            StopDetail.CI_WAIT,
            StopDetail.RESUME_RETRY,
            StopDetail.SLICE_END,
            StopDetail.BUDGET_YIELD,
            StopDetail.BUDGET_CUT,
            StopDetail.SUMMON_YIELD,
            StopDetail.PREFLIGHT_REFUSED,
            # msg-13117 A2 / msg-13119: the ``conductor stopped:`` line with
            # ``reason=claim_refused`` is this stop's requirement-2 record; no notice, no card.
            StopDetail.CLAIM_REFUSED,
        }
    ),
    NoticePolicy.EXISTING_POST: frozenset(
        {
            StopDetail.GUARD_I_REDIRECT,
            StopDetail.GO_GATE,
            StopDetail.SELF_HANDOFF,
            StopDetail.STALLED,
            StopDetail.UNSPAWNABLE_TARGET,
            StopDetail.MALFORMED_HANDOFF,
            StopDetail.MERGE_WAIT,
            StopDetail.PR_SETTLED,
            StopDetail.SPAWN_GAVE_UP,
            StopDetail.RUN_TIMEOUT,
            StopDetail.LAUNCH_STAND_DOWN,
            # Added in PR-A (rows named in the PR body for the gate):
            # a field / roster mismatch posts its ``conductor.stand_down`` notice;
            StopDetail.ROUTING_STAND_DOWN,
            # the PR gate's relay, already-reviewed note, admission escalation or ci-route post;
            StopDetail.GATE_POST_TO_HUMAN,
            # the continue-cap notice whose work is only on the shared clone;
            StopDetail.CONTINUE_CAP_UNPUSHED,
            # a NEXT that names nobody / a refused ``NEXT: operator`` posts its stand-down notice.
            StopDetail.MALFORMED,
        }
    ),
    NoticePolicy.EXISTING_EXIT_NONZERO: frozenset({StopDetail.ADAPTER_ERROR}),
    NoticePolicy.HEAD_EXPLAINS: frozenset(
        {
            StopDetail.EXPLICIT_HUMAN,
            StopDetail.OPERATOR_WORK,
            StopDetail.SETTLED,
            StopDetail.MISSING,
            StopDetail.EMPTY,
            StopDetail.DISPATCH_PARKED,
            # Added in PR-A: the head is a ``NEXT: pr-review`` whose ref does not parse, or this
            # run has no PR-gate orchestrator; nothing is posted today.
            StopDetail.GATE_UNAVAILABLE,
        }
    ),
}

#: Each detail's D3 row. Built from the rows so a detail in two rows fails the test that counts
#: row memberships, instead of being silently overwritten here.
NOTICE_POLICY: dict[StopDetail, NoticePolicy] = {
    detail: policy for policy, details in _ROWS.items() for detail in details
}


def resolve_stop_detail(reason: StopReason, detail: StopDetail | None) -> StopDetail:
    """The detail a stop on ``reason`` records.

    A reason with exactly one detail records it whatever ``detail`` says: callers whose reason is
    computed (``_gate_stop_reason`` turns ``HUMAN`` into ``SETTLED`` in a receiving thread) name
    the detail of the ``HUMAN`` branch, and that name does not apply to the other branch. A reason
    with more than one detail needs ``detail`` to be one of them, and raises :class:`ValueError`
    otherwise (tests/test_stop_detail.py::test_multi_detail_reason_requires_a_member).
    """
    allowed = DETAILS_BY_REASON[reason]
    if len(allowed) == 1:
        return next(iter(allowed))
    if detail is None or detail not in allowed:
        raise ValueError(
            f"stop reason {reason.value!r} needs a detail from "
            f"{sorted(d.value for d in allowed)}, got {detail!r}"
        )
    return detail


__all__ = [
    "DETAILS_BY_REASON",
    "NOTICE_POLICY",
    "NoticePolicy",
    "StopDetail",
    "resolve_stop_detail",
]
