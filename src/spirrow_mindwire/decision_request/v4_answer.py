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


def refer_back_diagnostic(kind: ReferBackKind) -> str:
    """The envelope ``error`` text of a refer-back of ``kind``.

    One builder for every refer-back's envelope text, so the text always names the kind
    (PR #720 gate round 1, Obj-1-10). Pinned by
    tests/test_v4_composer.py::test_refer_back_answer_becomes_referred_envelope.
    """
    return f"referred back to the agents ({kind.value})"


RECOMMENDATION_ABSENT_TIER_C = "tier_c_unwritable"
RECOMMENDATION_ABSENT_NOT_NEEDED = "not_needed"
_RECOMMENDATION_ABSENT_KINDS = (RECOMMENDATION_ABSENT_TIER_C, RECOMMENDATION_ABSENT_NOT_NEEDED)


@dataclass(frozen=True)
class RecommendationAbsent:
    """Why a human card carries no recommendation (msg-13952, narrowed by PR #762 gate
    round 1, Obj-1-5).

    ``kind`` is the kind IN FORCE, not the model's word for it. Only a Tier-C head may
    carry this block, and there it is always ``tier_c_unwritable`` (a legacy
    ``not_needed`` is normalized to it, msg-13953 Obj-4-1), so every record that
    :func:`validate_v4_card` accepts is a shortfall. ``shortfall`` keeps the
    comparison so a parsed ``not_needed`` is never counted as accepted-without-shortfall.
    """

    kind: str
    reason: str

    @property
    def shortfall(self) -> bool:
        return self.kind == RECOMMENDATION_ABSENT_TIER_C


@dataclass(frozen=True)
class HumanCard:
    """A validated human-route answer, with the recommendation-absence record if any."""

    output: DecisionRequestOutput
    recommendation_absent: RecommendationAbsent | None = None


def _no_recommendation_advice(tier_c: bool) -> str:
    """The recovery advice for a card that cannot carry a recommendation.

    A Tier-C head is never sent back, so its advice names the ``tier_c_unwritable``
    absence record instead of refer_back (PR #762 gate round 1, Obj-1-7; pinned by
    ``tests/test_v4_answer.py::test_tier_c_no_recommendation_advice_names_tier_c_unwritable``).
    """
    if tier_c:
        return (
            "on a Tier-C head answer shape H with recommendation_absent "
            '{"kind": "tier_c_unwritable", "reason": ...}; refer_back is refused there'
        )
    return "answer refer_back/needs_supplement instead"


def validate_v4_card(
    answer: object,
    *,
    tail_msg_ids: Collection[str],
    tail_used: int,
    tier_c: bool,
) -> HumanCard | ReferBack:
    """Validate one v4 answer against the head's Tier-C status (msg-13952 / msg-13958).

    ``tier_c`` is the CLI's reading of the head with the conductor's own
    ``declares_tier_c`` (an unreadable head counts as Tier-C); this module does not
    judge Tier-C itself. Rule 5's two cases, the first match deciding:

    1. ``tier_c`` head: a refer_back answer is refused (a Tier-C question is never sent
       back, v1.2 §0/§6); a card with no recommendation passes only with a
       ``recommendation_absent`` block, and is recorded as ``tier_c_unwritable``
       whatever kind the model named.
    2. otherwise: a card with no recommendation is refused, as before; no
       ``recommendation_absent`` block waives it on a non-Tier-C head. ``not_needed``
       is still parsed but waives nothing: a pure work / information request has no
       two options, so it is no decision card (PR #762 gate round 1, Obj-1-5, fix_cut;
       pinned by ``tests/test_v4_answer.py::test_not_needed_on_a_plain_head_is_refused``).

    A card that carries both a recommendation and a ``recommendation_absent`` block is
    refused. Pinned by ``tests/test_v4_answer.py`` (the ``test_kind*`` /
    ``test_tier_c_head*`` / ``test_absent*`` cases).
    """
    if not isinstance(answer, dict):
        raise DecisionComposerError(f"v5 answer must be a JSON object; got {type(answer).__name__}")
    route = answer.get("route")
    if route == ROUTE_HUMAN:
        return _validate_human(
            answer, tail_msg_ids=tail_msg_ids, tail_used=tail_used, tier_c=tier_c
        )
    if route == ROUTE_REFER_BACK:
        if tier_c:
            raise DecisionComposerError(
                "v5 refer_back on a Tier-C head is refused: a question that falls under the "
                "six articles goes to the person, never back to the agents (question "
                "etiquette v1.2 §0/§6)"
            )
        return _validate_refer_back(answer, tail_msg_ids=tail_msg_ids)
    raise DecisionComposerError(f"v5 answer has no valid route: {route!r}")


def validate_v4_answer(
    answer: object,
    *,
    tail_msg_ids: Collection[str],
    tail_used: int,
    tier_c: bool,
) -> DecisionRequestOutput | ReferBack:
    """:func:`validate_v4_card` without the absence record: the card or the refer-back.

    Pinned by ``tests/test_v4_answer.py`` — every rejection named in the docstring
    below has its own case there.

    Rejected (``DecisionComposerError``):

    - a decoded answer that is not a JSON object (an array, ``null``, a scalar);
    - ``route`` missing or not one of ``human`` / ``refer_back``;
    - human route: anything the v3 shape check rejects, fewer than 2 options, a
      recommendation that names no option, a blank ``recommendation_reason``, a
      recommendation given with an empty ``tail_msg_ids`` (rule 5 needs a tail fact
      behind it), and a missing / blank ``recommendation`` unless the head is Tier-C and
      the card carries a ``recommendation_absent`` block (see :func:`validate_v4_card`);
    - refer_back route: on a Tier-C head always; otherwise an unknown ``kind``, a blank
      ``reason``, any of ``question`` / ``options`` / ``recommendation`` /
      ``recommendation_reason`` present with any non-null value (an empty string or list
      included), a non-null ``goal_msg_id`` that is not a non-blank string in
      ``tail_msg_ids`` (either kind), and for ``means_only`` a missing ``goal_msg_id``.
    """
    verdict = validate_v4_card(
        answer, tail_msg_ids=tail_msg_ids, tail_used=tail_used, tier_c=tier_c
    )
    return verdict.output if isinstance(verdict, HumanCard) else verdict


def _parse_absent(raw: object) -> tuple[str, str] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise DecisionComposerError(
            f"v5 recommendation_absent must be an object or null; got {type(raw).__name__}"
        )
    kind = raw.get("kind")
    if kind not in _RECOMMENDATION_ABSENT_KINDS:
        raise DecisionComposerError(f"v5 recommendation_absent has unknown kind {kind!r}")
    reason = raw.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise DecisionComposerError("v5 recommendation_absent has an empty reason")
    return str(kind), reason.strip()


def _validate_human(
    answer: dict[str, Any],
    *,
    tail_msg_ids: Collection[str],
    tail_used: int,
    tier_c: bool,
) -> HumanCard:
    # Imported lazily so that claude_code can import this module without a cycle.
    from .claude_code import _shape_composer_answer

    absent = _parse_absent(answer.get("recommendation_absent"))
    output = _shape_composer_answer(answer, tail_used=tail_used)
    if output.recommendation is not None:
        if absent is not None:
            raise DecisionComposerError(
                "v5 human answer carries both a recommendation and recommendation_absent"
            )
        if not tail_msg_ids:
            raise DecisionComposerError(
                "v5 human answer with an empty tail: no tail fact can support the "
                "recommendation (rule 5) — " + _no_recommendation_advice(tier_c)
            )
        # _shape_composer_answer + DecisionRequestOutput already guarantee the
        # recommendation names an option and carries a non-empty reason.
        return HumanCard(output)
    if absent is None:
        raise DecisionComposerError(
            "v5 human answer has no recommendation and no recommendation_absent; a card "
            "without either is refused (question etiquette §5) — "
            + _no_recommendation_advice(tier_c)
        )
    kind, reason = absent
    if tier_c:
        return HumanCard(output, RecommendationAbsent(RECOMMENDATION_ABSENT_TIER_C, reason))
    raise DecisionComposerError(
        f"v5 human answer on a non-Tier-C head names {kind}; that waives "
        "nothing — give a recommendation or answer refer_back/needs_supplement"
    )


def _validate_refer_back(
    answer: dict[str, Any],
    *,
    tail_msg_ids: Collection[str],
) -> ReferBack:
    present = [k for k in _REFER_BACK_FORBIDDEN_KEYS if answer.get(k) is not None]
    if present:
        raise DecisionComposerError(
            f"v5 refer_back answer must not carry {present}; it names no card"
        )
    kind_raw = answer.get("kind")
    try:
        kind = ReferBackKind(str(kind_raw))
    except ValueError as exc:
        raise DecisionComposerError(f"v5 refer_back has unknown kind {kind_raw!r}") from exc
    reason = answer.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise DecisionComposerError("v5 refer_back has an empty reason")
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
                f"v5 refer_back goal_msg_id must be null or a msg-id in the tail; got {goal_raw!r}"
            )
        goal = goal_raw.strip()
    if kind is ReferBackKind.MEANS_ONLY and goal is None:
        raise DecisionComposerError(
            f"v5 means_only must cite a goal_msg_id present in the tail; got {goal_raw!r}"
        )
    return ReferBack(kind=kind, reason=reason.strip(), goal_msg_id=goal)


__all__ = [
    "RECOMMENDATION_ABSENT_NOT_NEEDED",
    "RECOMMENDATION_ABSENT_TIER_C",
    "REFER_BACK_EXTRAS_KEYS",
    "ROUTE_HUMAN",
    "ROUTE_REFER_BACK",
    "HumanCard",
    "RecommendationAbsent",
    "ReferBack",
    "refer_back_diagnostic",
    "validate_v4_answer",
    "validate_v4_card",
]
