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

REFER_BACK_EXTRAS_KEYS: tuple[str, ...] = (
    "composer_route",
    "refer_back_kind",
    "refer_back_reason",
    "refer_back_goal",
    "refer_back_tier_c_substituted",
)
"""The envelope extras keys that carry a refer-back. ``composer_route`` is written by
:class:`.claude_code.ClaudeCodeComposer`, the others by :func:`.cli.compose_once`. A
result the attempt runner does not take (PR #720) drops all of them, so a discarded
refer-back cannot be read as one (PR #720 gate round 1, Obj-1-5 / Obj-1-12)."""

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


def refer_back_diagnostic(kind: ReferBackKind) -> str:
    """The envelope ``error`` text of a refer-back of ``kind``.

    One builder for the composer's exception and the Tier-C substitution, so the text
    always names the kind that is in force (PR #720 gate round 1, Obj-1-10). Pinned by
    tests/test_v4_composer.py::TestTierCSubstitution::test_tier_c_head_turns_means_only_into_needs_supplement.
    """
    return f"referred back to the agents ({kind.value})"


TIER_C_SUBSTITUTED_REASON = (
    "This question must be treated as Tier-C, because it needs a human's authority or "
    "that cannot be ruled out: the agents must not settle it themselves. Add the "
    "information a human needs to decide it, then ask again."
)
"""The reason a Tier-C substitution carries in place of the model's own. The model's
``means_only`` reason tells the agents to choose the means themselves, which is exactly
what a Tier-C question forbids, so it is not carried over (PR #721 gate round 1, Obj-1-1).
The wording covers both a confirmed Tier-C head and an unread head that cannot be cleared
(PR #721 gate round 2, Obj-2-1). Pinned by
tests/test_v4_answer.py::test_tier_c_substitution_drops_a_delegating_reason and
tests/test_v4_composer.py::TestTierCSubstitution::test_unread_head_is_treated_as_tier_c."""


def substitute_for_tier_c(refer_back: ReferBack) -> ReferBack:
    """The refer-back as it stands on a Tier-C head: ``means_only`` becomes
    ``needs_supplement`` with the fixed :data:`TIER_C_SUBSTITUTED_REASON` (rev.2 §2: a
    Tier-C question is never one the agents may settle themselves); any other kind is
    returned unchanged.

    The one place this rule lives (PR #720 gate round 1, Obj-1-11); the CLI applies it
    where the head's full body is known. Pinned by
    tests/test_v4_answer.py::test_tier_c_substitution and
    tests/test_v4_answer.py::test_tier_c_substitution_drops_a_delegating_reason.
    """
    if refer_back.kind is not ReferBackKind.MEANS_ONLY:
        return refer_back
    return ReferBack(
        kind=ReferBackKind.NEEDS_SUPPLEMENT,
        reason=TIER_C_SUBSTITUTED_REASON,
        goal_msg_id=refer_back.goal_msg_id,
        tier_c_substituted=True,
    )


def validate_v4_answer(
    answer: object,
    *,
    tail_msg_ids: Collection[str],
    tail_used: int,
) -> DecisionRequestOutput | ReferBack:
    """Validate one v4 answer; return the human card or the refer-back.

    Pinned by ``tests/test_v4_answer.py`` — every rejection named in the docstring
    below has its own case there.

    Rejected (``DecisionComposerError``):

    - a decoded answer that is not a JSON object (an array, ``null``, a scalar);
    - ``route`` missing or not one of ``human`` / ``refer_back``;
    - human route: an empty ``tail_msg_ids`` (rule 5 needs a tail fact behind the
      recommendation, and an empty tail has none), anything the v3 shape check
      rejects, fewer than 2 options, a
      missing / blank ``recommendation``, a recommendation that names no option, a
      blank ``recommendation_reason``;
    - refer_back route: an unknown ``kind``, a blank ``reason``, any of
      ``question`` / ``options`` / ``recommendation`` / ``recommendation_reason``
      present with any non-null value (an empty string or list included), a non-null
      ``goal_msg_id`` that is not a non-blank string in ``tail_msg_ids`` (either kind),
      and for ``means_only`` a missing ``goal_msg_id``.

    The Tier-C substitution is not done here: see :func:`substitute_for_tier_c`.
    """
    if not isinstance(answer, dict):
        raise DecisionComposerError(f"v4 answer must be a JSON object; got {type(answer).__name__}")
    route = answer.get("route")
    if route == ROUTE_HUMAN:
        if not tail_msg_ids:
            raise DecisionComposerError(
                "v4 human answer with an empty tail: no tail fact can support the "
                "recommendation (rule 5) — answer refer_back/needs_supplement instead"
            )
        return _validate_human(answer, tail_used=tail_used)
    if route == ROUTE_REFER_BACK:
        return _validate_refer_back(answer, tail_msg_ids=tail_msg_ids)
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
) -> ReferBack:
    present = [k for k in _REFER_BACK_FORBIDDEN_KEYS if answer.get(k) is not None]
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
    goal: str | None = None
    if goal_raw is not None:
        # Every supplied goal, whatever the kind, must be a message of the tail
        # (PR #721 gate round 1, Obj-1-4).
        # A blank goal is refused on its own, whatever the tail holds (round 2, Obj-2-2).
        if (
            not isinstance(goal_raw, str)
            or not goal_raw.strip()
            or goal_raw.strip() not in tail_msg_ids
        ):
            raise DecisionComposerError(
                f"v4 refer_back goal_msg_id must be null or a msg-id in the tail; got {goal_raw!r}"
            )
        goal = goal_raw.strip()
    if kind is ReferBackKind.MEANS_ONLY and goal is None:
        raise DecisionComposerError(
            f"v4 means_only must cite a goal_msg_id present in the tail; got {goal_raw!r}"
        )
    return ReferBack(kind=kind, reason=reason.strip(), goal_msg_id=goal)


__all__ = [
    "REFER_BACK_EXTRAS_KEYS",
    "ROUTE_HUMAN",
    "ROUTE_REFER_BACK",
    "TIER_C_SUBSTITUTED_REASON",
    "ReferBack",
    "refer_back_diagnostic",
    "substitute_for_tier_c",
    "validate_v4_answer",
]
