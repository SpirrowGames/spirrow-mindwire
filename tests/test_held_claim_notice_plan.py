"""T48 A2b-2a: :func:`plan_held_claims_notice`, the run-end plan for a run holding claims.

Design: msg-14962 as amended by msg-14964 (Einstein's go). The empty-claims case is the caller's
early return (A2b-2b) and is not tested here. ``author`` is not an input of the function, so the
same-author case is tested at conductor level in A2b-2b.
"""

from __future__ import annotations

import pytest

from spirrow_mindwire.conductor.held_claim_notice import (
    NoticeRoute,
    held_claims_log_line,
    plan_held_claims_notice,
    render_held_claims_notice,
)
from spirrow_mindwire.identity.claim_gate import NoticeKind

# A role post that ``run_end_route`` sends to POST when it is the newest message: it hands to a
# participant and carries none of the protected prefixes.
_HANDOFF = "done\n\nNEXT: Bohr"
_HELD = ["rid-A", "rid-B"]
_KINDS = {"rid-A": NoticeKind.EXIT_CONFIRMED, "rid-B": NoticeKind.EXIT_UNCONFIRMED}
_ORDERED = [NoticeKind.EXIT_CONFIRMED, NoticeKind.EXIT_UNCONFIRMED]


@pytest.mark.parametrize(
    ("held", "kinds", "counts"),
    [
        (_HELD, {"rid-A": NoticeKind.EXIT_CONFIRMED}, "held=2 kinds=1"),
        (_HELD, {**_KINDS, "rid-C": NoticeKind.EXIT_CONFIRMED}, "held=2 kinds=3"),
        (
            _HELD,
            {"rid-A": NoticeKind.EXIT_CONFIRMED, "rid-C": NoticeKind.EXIT_UNCONFIRMED},
            "held=2 kinds=2",
        ),
        (["rid-A", "rid-A"], {"rid-A": NoticeKind.EXIT_CONFIRMED}, "held=2 kinds=1"),
    ],
    ids=["missing-key", "extra-key", "substituted-key", "duplicate-held"],
)
def test_incomplete_kinds_logs_and_never_posts(
    held: list[str], kinds: dict[str, NoticeKind], counts: str
) -> None:
    plan = plan_held_claims_notice(
        held=held,
        kinds=kinds,
        last_role_post_id="m-1",
        last_role_post=_HANDOFF,
        latest_msg_id="m-1",
    )
    assert plan.route is NoticeRoute.LOG
    assert plan.text == f"identity_claim.held_at_run_end kinds_incomplete {counts}"
    assert "rid-" not in plan.text


@pytest.mark.parametrize(
    ("recorded_id", "latest_id"),
    [("m-1", None), (None, "m-1"), (None, None)],
    ids=["latest-unreadable", "no-record", "neither"],
)
def test_unreadable_latest_or_empty_record_logs(
    recorded_id: str | None, latest_id: str | None
) -> None:
    plan = plan_held_claims_notice(
        held=_HELD,
        kinds=_KINDS,
        last_role_post_id=recorded_id,
        last_role_post=_HANDOFF if recorded_id else None,
        latest_msg_id=latest_id,
    )
    assert plan.route is NoticeRoute.LOG
    assert plan.text == held_claims_log_line(_ORDERED)


def test_id_mismatch_logs() -> None:
    plan = plan_held_claims_notice(
        held=_HELD,
        kinds=_KINDS,
        last_role_post_id="m-1",
        last_role_post=_HANDOFF,
        latest_msg_id="m-2",
    )
    assert plan.route is NoticeRoute.LOG
    assert plan.text == held_claims_log_line(_ORDERED)


def test_id_match_on_a_post_eligible_handoff_posts() -> None:
    # POST because ``_HANDOFF`` is a post ``run_end_route`` would send to POST; the id match only
    # makes ``role_post_is_latest`` true.
    plan = plan_held_claims_notice(
        held=_HELD,
        kinds=_KINDS,
        last_role_post_id="m-1",
        last_role_post=_HANDOFF,
        latest_msg_id="m-1",
    )
    assert plan.route is NoticeRoute.POST
    assert plan.text == render_held_claims_notice(_ORDERED, last_role_post=_HANDOFF)


def test_id_match_still_defers_to_run_end_route() -> None:
    post = "waiting\n\nHUMAN-TASK: do it\nTIER-C-CHECK: none\nNEXT: human"
    plan = plan_held_claims_notice(
        held=_HELD, kinds=_KINDS, last_role_post_id="m-1", last_role_post=post, latest_msg_id="m-1"
    )
    assert plan.route is NoticeRoute.LOG
