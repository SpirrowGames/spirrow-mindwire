"""Strict validation of composer prompt-v4 answers (design rev.2 §1/§2, msg-12836)."""

from __future__ import annotations

from typing import Any

import pytest

from spirrow_mindwire.decision_request.exceptions import DecisionComposerError
from spirrow_mindwire.decision_request.recovery_contract import ReferBackKind
from spirrow_mindwire.decision_request.v4_answer import ReferBack, validate_v4_answer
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


def _run(answer: dict[str, Any], *, tier_c: bool = False) -> DecisionRequestOutput | ReferBack:
    return validate_v4_answer(answer, tail_msg_ids=TAIL, tail_used=2, head_is_tier_c=tier_c)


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
    ],
)
def test_refer_back_carrying_card_fields_is_refused(extra: dict[str, Any]) -> None:
    with pytest.raises(DecisionComposerError):
        _run(_refer(**extra))


def test_tier_c_means_only_becomes_needs_supplement() -> None:
    out = _run(_refer(), tier_c=True)
    assert isinstance(out, ReferBack)
    assert out.kind is ReferBackKind.NEEDS_SUPPLEMENT
    assert out.tier_c_substituted is True


def test_tier_c_human_card_is_unchanged() -> None:
    assert isinstance(_run(_human(), tier_c=True), DecisionRequestOutput)
