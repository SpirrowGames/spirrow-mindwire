"""Strict validation of composer prompt-v4 answers (design rev.2 §1/§2, msg-12836)."""

from __future__ import annotations

from typing import Any

import pytest

from spirrow_mindwire.decision_request.exceptions import DecisionComposerError
from spirrow_mindwire.decision_request.recovery_contract import ReferBackKind
from spirrow_mindwire.decision_request.v4_answer import (
    TIER_C_SUBSTITUTED_REASON,
    ReferBack,
    substitute_for_tier_c,
    validate_v4_answer,
)
from spirrow_mindwire.decision_request.value_objects import DecisionRequestOutput

TAIL = ("msg-1", "msg-2")


def _human(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "route": "human",
        "question": "Players see a stutter. Which matters more?",
        "options": [
            {"id": "A", "label": "Keep frame pacing even", "gain": "no stutter", "loss": "1 day"},
            {"id": "B", "label": "Raise the average", "gain": "faster", "loss": "stutter stays"},
        ],
        "recommendation": "A",
        "recommendation_reason": "msg-2 reports the stutter is what players complain about",
        "unknowns": [],
    }
    base.update(over)
    return base


def _refer(**over: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "route": "refer_back",
        "kind": "means_only",
        "reason": "Frame count vs wall time is a means; the goal is in msg-1.",
        "goal_msg_id": "msg-1",
    }
    base.update(over)
    return base


def _run(answer: object) -> DecisionRequestOutput | ReferBack:
    return validate_v4_answer(answer, tail_msg_ids=TAIL, tail_used=2)


def test_human_with_recommendation_validates() -> None:
    out = _run(_human())
    assert isinstance(out, DecisionRequestOutput)
    assert out.recommendation == "A"


@pytest.mark.parametrize(
    "over",
    [
        {"recommendation": None, "recommendation_reason": None},
        {"recommendation": "", "recommendation_reason": ""},
        {"recommendation": "C"},
        {"recommendation_reason": ""},
        {"options": [{"id": "A", "label": "only", "gain": "g", "loss": "l"}]},
    ],
)
def test_human_without_a_valid_recommendation_is_refused(over: dict[str, Any]) -> None:
    with pytest.raises(DecisionComposerError):
        _run(_human(**over))


@pytest.mark.parametrize("route", [None, "", "operator", "HUMAN"])
def test_missing_or_unknown_route_is_refused(route: Any) -> None:
    with pytest.raises(DecisionComposerError):
        _run(_human(route=route))


def test_means_only_validates_with_goal_in_tail() -> None:
    out = _run(_refer())
    assert out == ReferBack(
        kind=ReferBackKind.MEANS_ONLY,
        reason="Frame count vs wall time is a means; the goal is in msg-1.",
        goal_msg_id="msg-1",
    )


@pytest.mark.parametrize("goal", [None, "", "msg-99"])
def test_means_only_without_a_goal_in_the_tail_is_refused(goal: Any) -> None:
    with pytest.raises(DecisionComposerError):
        _run(_refer(goal_msg_id=goal))


def test_needs_supplement_needs_no_goal() -> None:
    out = _run(_refer(kind="needs_supplement", goal_msg_id=None))
    assert isinstance(out, ReferBack)
    assert out.kind is ReferBackKind.NEEDS_SUPPLEMENT


@pytest.mark.parametrize("kind", [None, "false_choice", "no_recommendation"])
def test_unknown_kind_is_refused(kind: Any) -> None:
    with pytest.raises(DecisionComposerError):
        _run(_refer(kind=kind))


@pytest.mark.parametrize("reason", [None, "", "   "])
def test_blank_reason_is_refused(reason: Any) -> None:
    with pytest.raises(DecisionComposerError):
        _run(_refer(reason=reason))


@pytest.mark.parametrize(
    "extra",
    [
        {"question": "q?"},
        {"options": [{"id": "A"}]},
        {"recommendation": "A"},
        {"recommendation_reason": "r"},
        # Empty values are still card fields (PR #720 gate round 1, Obj-1-7).
        {"question": ""},
        {"options": []},
        {"recommendation": ""},
        {"recommendation_reason": ""},
    ],
)
def test_refer_back_carrying_card_fields_is_refused(extra: dict[str, Any]) -> None:
    with pytest.raises(DecisionComposerError):
        _run(_refer(**extra))


@pytest.mark.parametrize("answer", [[], None, "human", 3, True, [_refer()]])
def test_non_object_answer_is_refused(answer: object) -> None:
    # PR #720 gate round 1, Obj-1-6: valid JSON with a non-object root.
    with pytest.raises(DecisionComposerError, match="JSON object"):
        _run(answer)


def test_tier_c_substitution() -> None:
    means = _run(_refer())
    assert isinstance(means, ReferBack)
    out = substitute_for_tier_c(means)
    assert out.kind is ReferBackKind.NEEDS_SUPPLEMENT
    assert out.tier_c_substituted is True
    assert out.reason == TIER_C_SUBSTITUTED_REASON
    assert out.goal_msg_id == means.goal_msg_id
    supplement = _run(_refer(kind="needs_supplement", goal_msg_id=None))
    assert isinstance(supplement, ReferBack)
    assert substitute_for_tier_c(supplement) == supplement


def test_tier_c_substitution_drops_a_delegating_reason() -> None:
    # PR #721 gate round 1, Obj-1-1: a means_only reason that tells the agents to decide
    # must not survive into the Tier-C needs_supplement.
    delegating = (
        "The goal is established in msg-1. The agents should choose the implementation themselves."
    )
    means = _run(_refer(reason=delegating))
    assert isinstance(means, ReferBack)
    out = substitute_for_tier_c(means)
    assert out.reason == TIER_C_SUBSTITUTED_REASON
    assert delegating not in out.reason


def test_human_with_an_empty_tail_is_refused() -> None:
    # PR #721 gate round 1, Obj-1-3: no tail fact can support a recommendation.
    with pytest.raises(DecisionComposerError, match="empty tail"):
        validate_v4_answer(_human(), tail_msg_ids=set(), tail_used=0)


@pytest.mark.parametrize("goal", ["msg-404", 42, "", "   ", ["msg-1"]])
def test_needs_supplement_with_a_bad_goal_is_refused(goal: Any) -> None:
    # PR #721 gate round 1, Obj-1-4: a non-null goal must be a msg-id of the tail.
    with pytest.raises(DecisionComposerError, match="goal_msg_id"):
        _run(_refer(kind="needs_supplement", goal_msg_id=goal))


@pytest.mark.parametrize("kind", ["means_only", "needs_supplement"])
@pytest.mark.parametrize("goal", ["", "   "])
def test_blank_goal_is_refused_even_if_the_tail_holds_a_blank_id(kind: str, goal: str) -> None:
    # PR #721 gate round 2, Obj-2-2: membership alone let a stripped "" through.
    with pytest.raises(DecisionComposerError, match="goal_msg_id"):
        validate_v4_answer(
            _refer(kind=kind, goal_msg_id=goal), tail_msg_ids={"", "msg-1"}, tail_used=2
        )


def test_needs_supplement_with_a_tail_goal_validates() -> None:
    out = _run(_refer(kind="needs_supplement", goal_msg_id="msg-2"))
    assert isinstance(out, ReferBack)
    assert out.goal_msg_id == "msg-2"
