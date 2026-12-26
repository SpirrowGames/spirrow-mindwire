"""Strict validation of composer prompt-v4 answers (design rev.2 §1/§2, msg-12836)."""

from __future__ import annotations

from typing import Any

import pytest

from spirrow_mindwire.decision_request.exceptions import DecisionComposerError
from spirrow_mindwire.decision_request.recovery_contract import ReferBackKind
from spirrow_mindwire.decision_request.v4_answer import (
    RECOMMENDATION_ABSENT_TIER_C,
    HumanCard,
    ReferBack,
    validate_v4_answer,
    validate_v4_card,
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
    return validate_v4_answer(answer, tail_msg_ids=TAIL, tail_used=2, tier_c=False)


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


def test_human_with_an_empty_tail_is_refused() -> None:
    # PR #721 gate round 1, Obj-1-3: no tail fact can support a recommendation.
    with pytest.raises(DecisionComposerError, match="empty tail"):
        validate_v4_answer(_human(), tail_msg_ids=set(), tail_used=0, tier_c=False)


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
            _refer(kind=kind, goal_msg_id=goal),
            tail_msg_ids={"", "msg-1"},
            tail_used=2,
            tier_c=False,
        )


def test_needs_supplement_with_a_tail_goal_validates() -> None:
    out = _run(_refer(kind="needs_supplement", goal_msg_id="msg-2"))
    assert isinstance(out, ReferBack)
    assert out.goal_msg_id == "msg-2"


# ---- rule 5's three kinds (msg-13952 / msg-13953 Obj-4-1 / msg-13958) -------------------

_NO_REC = {"recommendation": None, "recommendation_reason": None}


def _absent(kind: str, reason: str = "the head asks only for a password") -> dict[str, Any]:
    return {"recommendation_absent": {"kind": kind, "reason": reason}}


def _card(answer: dict[str, Any], *, tier_c: bool) -> HumanCard | ReferBack:
    return validate_v4_card(answer, tail_msg_ids=TAIL, tail_used=2, tier_c=tier_c)


def test_kind1_tier_c_head_without_recommendation_passes_as_a_shortfall() -> None:
    out = _card(_human(**_NO_REC, **_absent("tier_c_unwritable")), tier_c=True)
    assert isinstance(out, HumanCard)
    assert out.output.recommendation is None
    assert out.recommendation_absent is not None
    assert out.recommendation_absent.kind == RECOMMENDATION_ABSENT_TIER_C
    assert out.recommendation_absent.shortfall is True


def test_kind1_wins_when_the_model_says_not_needed_on_a_tier_c_head() -> None:
    out = _card(_human(**_NO_REC, **_absent("not_needed")), tier_c=True)
    assert isinstance(out, HumanCard)
    assert out.recommendation_absent is not None
    assert out.recommendation_absent.kind == RECOMMENDATION_ABSENT_TIER_C
    assert out.recommendation_absent.shortfall is True


def test_not_needed_on_a_plain_head_is_refused() -> None:
    # PR #762 gate round 1, Obj-1-5 (fix_cut): not_needed no longer waives the
    # recommendation; before, this passed as a card with no shortfall.
    with pytest.raises(DecisionComposerError, match="names not_needed; that waives nothing"):
        _card(_human(**_NO_REC, **_absent("not_needed")), tier_c=False)


@pytest.mark.parametrize("tier_c", [True, False])
@pytest.mark.parametrize("reason", ["", "   ", None])
def test_absent_block_without_a_reason_is_refused(tier_c: bool, reason: Any) -> None:
    answer = _human(**_NO_REC, recommendation_absent={"kind": "not_needed", "reason": reason})
    with pytest.raises(DecisionComposerError):
        _card(answer, tier_c=tier_c)


@pytest.mark.parametrize("raw", [{"kind": "other", "reason": "x"}, "not_needed", ["x"]])
def test_absent_block_of_an_unknown_shape_is_refused(raw: Any) -> None:
    with pytest.raises(DecisionComposerError):
        _card(_human(**_NO_REC, recommendation_absent=raw), tier_c=True)


def test_tier_c_unwritable_on_a_plain_head_waives_nothing() -> None:
    with pytest.raises(DecisionComposerError):
        _card(_human(**_NO_REC, **_absent("tier_c_unwritable")), tier_c=False)


@pytest.mark.parametrize("tier_c", [True, False])
def test_kind3_no_recommendation_and_no_absent_block_is_refused(tier_c: bool) -> None:
    with pytest.raises(DecisionComposerError):
        _card(_human(**_NO_REC), tier_c=tier_c)


@pytest.mark.parametrize("kind", ["tier_c_unwritable", "not_needed"])
@pytest.mark.parametrize("tier_c", [True, False])
def test_absent_block_beside_a_recommendation_is_refused(kind: str, tier_c: bool) -> None:
    with pytest.raises(DecisionComposerError):
        _card(_human(**_absent(kind)), tier_c=tier_c)


@pytest.mark.parametrize(
    "answer",
    [
        {
            "route": "refer_back",
            "kind": "means_only",
            "reason": "pick a tool",
            "goal_msg_id": "msg-1",
        },
        {
            "route": "refer_back",
            "kind": "needs_supplement",
            "reason": "no fact",
            "goal_msg_id": None,
        },
    ],
)
def test_tier_c_head_refuses_both_refer_back_kinds(answer: dict[str, Any]) -> None:
    # The same answers validate as refer-backs on a plain head ...
    assert isinstance(_card(dict(answer), tier_c=False), ReferBack)
    # ... and are an error (the ERROR envelope, never REFERRED) on a Tier-C head.
    with pytest.raises(DecisionComposerError):
        _card(dict(answer), tier_c=True)


def test_recommended_card_on_a_tier_c_head_has_no_absent_record() -> None:
    out = _card(_human(), tier_c=True)
    assert isinstance(out, HumanCard)
    assert out.recommendation_absent is None
    assert out.output.recommendation == "A"


def test_validate_v4_answer_default_is_unchanged_for_a_plain_head() -> None:
    assert isinstance(_run(_human()), DecisionRequestOutput)
    with pytest.raises(DecisionComposerError):
        _run(_human(**_NO_REC))


def test_tier_c_no_recommendation_advice_names_tier_c_unwritable() -> None:
    # PR #762 gate round 1, Obj-1-7: a Tier-C head is never sent back, so neither
    # rejection may advise refer_back there; a plain head keeps the old advice.
    with pytest.raises(DecisionComposerError) as missing:
        _card(_human(**_NO_REC), tier_c=True)
    with pytest.raises(DecisionComposerError) as empty_tail:
        validate_v4_card(_human(), tail_msg_ids=set(), tail_used=0, tier_c=True)
    for exc in (missing.value, empty_tail.value):
        assert "tier_c_unwritable" in str(exc)
        assert "refer_back/needs_supplement" not in str(exc)
    with pytest.raises(DecisionComposerError, match="refer_back/needs_supplement"):
        _card(_human(**_NO_REC), tier_c=False)
    with pytest.raises(DecisionComposerError, match="refer_back/needs_supplement"):
        validate_v4_card(_human(), tail_msg_ids=set(), tail_used=0, tier_c=False)
