"""Strict validation of a composer prompt-v4 answer.

Thread T-decision-composer-prompt-v4-question-etiquette (design rev.2 §1/§2, msg-12836,
kept through rev.11). Prompt v4 lets the model answer in exactly two shapes::

    {"route": "human", "question": .., "options": [..], "recommendation": "A",
     "recommendation_reason": .., "unknowns": [..]}
    {"route": "refer_back", "kind": "means_only" | "needs_supplement",
     "reason": "..", "goal_msg_id": "msg-.." | null}

The norms a machine can check live HERE, not only in the prompt wording (rev.2 §2):
a human-route answer without a recommendation never validates, whatever the prompt
says, so reverting a sentence of the prompt cannot let a recommendation-less card
through. Everything that fails raises :class:`DecisionComposerError`; the caller
counts that as a failed attempt (rev.7 §0).

Older envelopes (prompt v3 and before) are untouched: they never reach this module,
and :meth:`DecisionRequestEnvelope.from_json` keeps accepting a null recommendation.
"""

from __future__ import annotations

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any

from .exceptions import DecisionComposerError
from .recovery_contract import ReferBackKind
from .value_objects import DecisionRequestOutput

ROUTE_HUMAN = "human"
ROUTE_REFER_BACK = "refer_back"

_REFER_BACK_FORBIDDEN_KEYS = ("question", "options", "recommendation", "recommendation_reason")


@dataclass(frozen=True)
class ReferBack:
    """A validated refer-back answer."""

    kind: ReferBackKind
    reason: str
    goal_msg_id: str | None
    tier_c_substituted: bool = False
    """True when the model said ``means_only`` on a Tier-C head and the code turned it
    into ``needs_supplement`` (rev.2 §2: a Tier-C question is never one the agents may
    settle themselves)."""


def validate_v4_answer(
    answer: dict[str, Any],
    *,
    tail_msg_ids: Collection[str],
    tail_used: int,
    head_is_tier_c: bool,
) -> DecisionRequestOutput | ReferBack:
    """Validate one v4 answer; return the human card or the refer-back.

    Pinned by ``tests/test_v4_answer.py`` — every rejection named in the docstring
    below has its own case there.

    Rejected (``DecisionComposerError``):

    - ``route`` missing or not one of ``human`` / ``refer_back``;
    - human route: anything the v3 shape check rejects, fewer than 2 options, a
      missing / blank ``recommendation``, a recommendation that names no option, a
      blank ``recommendation_reason``;
    - refer_back route: an unknown ``kind``, a blank ``reason``, any of
      ``question`` / ``options`` / ``recommendation`` / ``recommendation_reason``
      present with a non-null value, and for ``means_only`` a ``goal_msg_id`` that
      is not one of ``tail_msg_ids``.
    """
    route = answer.get("route")
    if route == ROUTE_HUMAN:
        return _validate_human(answer, tail_used=tail_used)
    if route == ROUTE_REFER_BACK:
        return _validate_refer_back(
            answer, tail_msg_ids=tail_msg_ids, head_is_tier_c=head_is_tier_c
        )
    raise DecisionComposerError(f"v4 answer has no valid route: {route!r}")


def _validate_human(answer: dict[str, Any], *, tail_used: int) -> DecisionRequestOutput:
    # Imported lazily so that claude_code can import this module without a cycle.
    from .claude_code import _shape_composer_answer

    output = _shape_composer_answer(answer, tail_used=tail_used)
    if output.recommendation is None:
        raise DecisionComposerError(
            "v4 human answer has no recommendation; a card without one is refused "
            "(question etiquette §5) — answer refer_back/needs_supplement instead"
        )
    # _shape_composer_answer + DecisionRequestOutput already guarantee the
    # recommendation names an option and carries a non-empty reason.
    return output


def _validate_refer_back(
    answer: dict[str, Any],
    *,
    tail_msg_ids: Collection[str],
    head_is_tier_c: bool,
) -> ReferBack:
    present = [k for k in _REFER_BACK_FORBIDDEN_KEYS if answer.get(k) not in (None, "", [])]
    if present:
        raise DecisionComposerError(
            f"v4 refer_back answer must not carry {present}; it names no card"
        )
    kind_raw = answer.get("kind")
    try:
        kind = ReferBackKind(str(kind_raw))
    except ValueError as exc:
        raise DecisionComposerError(f"v4 refer_back has unknown kind {kind_raw!r}") from exc
    reason = answer.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise DecisionComposerError("v4 refer_back has an empty reason")
    goal_raw = answer.get("goal_msg_id")
    goal = goal_raw.strip() if isinstance(goal_raw, str) and goal_raw.strip() else None
    if kind is ReferBackKind.MEANS_ONLY and (goal is None or goal not in tail_msg_ids):
        raise DecisionComposerError(
            f"v4 means_only must cite a goal_msg_id present in the tail; got {goal_raw!r}"
        )
    if head_is_tier_c and kind is ReferBackKind.MEANS_ONLY:
        return ReferBack(
            kind=ReferBackKind.NEEDS_SUPPLEMENT,
            reason=reason.strip(),
            goal_msg_id=goal,
            tier_c_substituted=True,
        )
    return ReferBack(kind=kind, reason=reason.strip(), goal_msg_id=goal)


__all__ = ["ROUTE_HUMAN", "ROUTE_REFER_BACK", "ReferBack", "validate_v4_answer"]
