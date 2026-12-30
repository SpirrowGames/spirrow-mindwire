"""The final check's orchestration (T-pr-gate-cap-final-closure-check, design v2..v10).

This module strings the pure parts of :mod:`.final_check` and the file I/O of
:mod:`.final_check_store` together. Everything that touches GitHub, Lexora or the chatroom is
passed in as a :class:`FinalCheckPorts` callable, so the order of the steps — the part the
design's one-shot guarantee (msg-12644 D-2) rests on — is tested without the network.

The order (design v2 §1/§5, v5 §1/§2, v6 §1/§3): per-PR lock (held to the end) → strict review
read (a failure stops: v6 §1) → ``entry`` from that same snapshot → sidecar → :func:`decide_state`
(rows 1..4 act without the model; row 5 without the cap returns ``None``) → ``fc_claim``, before
anything else (the final check is spent from here, v2 §1 B1) → ``prepare`` (a reason goes to the
human without a call) → one model call, no retry or fallback (msg-12781) → codex check →
:func:`judge_output` → ``fc_result`` → head/CI re-read → post.

Who reads the posts and where they go when the thread is gone (OBL-CHATROOM-PRODUCER-READER-
SURFACE): every post goes through the caller's ``post`` port, which is the PR gate's existing
``_post_and_submit``. Its reader is the human deciding the PR (the GitHub review) and the
thread's participants (the relay); its fallback surface is the GitHub review itself, which the
existing post path submits whether or not the chatroom relay lands. This module adds no new
chatroom producer.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any

from .final_check import (
    OUTCOME_APPROVE,
    OUTCOME_HUMAN,
    R_BACKEND_UNVERIFIED,
    R_CI_CHANGED,
    R_FINAL_CHECK_INTERRUPTED,
    R_HEAD_MOVED,
    R_MODEL_UNAVAILABLE,
    Action,
    OpenObjection,
    claim_record,
    decide_state,
    judge_output,
    new_claim_id,
    override_record,
    render_marker,
    result_record,
    trusted_fc_markers,
)
from .final_check_store import FinalCheckStore
from .principles import CODEX_BACKEND

logger = logging.getLogger(__name__)


class ModelUnavailableError(RuntimeError):
    """The naysayer tier refused (Lexora 502 or another non-2xx). Not retried (v3 §1)."""


class ModelInterruptedError(RuntimeError):
    """The request was sent and its outcome is unknown (timeout / transport). Not retried; the
    final check is spent and goes to the human as ``final_check_interrupted`` (v3 §1)."""


@dataclass(frozen=True)
class Prepared:
    """What the model is asked about. Built by the caller's ``prepare`` port; ``system`` and
    ``prompt`` are exactly the pair the byte budget was measured on."""

    system: str
    prompt: str
    objections: Sequence[OpenObjection]
    hunk_refs: Sequence[str]
    facts: dict[str, Any] = field(default_factory=dict)  # for the decision card


@dataclass(frozen=True)
class Refused:
    """``prepare`` could not build complete material; goes to the human with this reason."""

    reason: str
    facts: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ModelReply:
    text: str
    backend: str | None  # read back from the cost row; ``None`` when it could not be read


@dataclass(frozen=True)
class HeadCi:
    head_sha: str | None
    ci_success: bool


@dataclass(frozen=True)
class Entry:
    """What the locked review snapshot says. ``start``: cap hit, a new head, and the last
    verdict went out through the outbox (v5 §4)."""

    start: bool
    latest_verdict_review_id_on_head: str | None


@dataclass(frozen=True)
class FinalCheckPorts:
    #: The PR's reviews, read strictly (raises on any failure).
    fetch_reviews: Callable[[], Awaitable[Sequence[Any]]]
    #: Open objection set + interdiff + prompt, or the reason they are incomplete.
    prepare: Callable[[], Awaitable[Prepared | Refused]]
    #: One call (system, user) to the naysayer tier. Raises :class:`ModelUnavailableError` on a 502.
    call_model: Callable[[str, str], Awaitable[ModelReply]]
    #: Head and CI, read again right before the post.
    recheck: Callable[[], Awaitable[HeadCi]]
    #: Post one body: ``outcome`` is ``approve`` (APPROVE review) or ``human`` (COMMENT).
    post: Callable[[str, str], Awaitable[None]]
    #: Reads :class:`Entry` from the reviews fetched under the per-PR lock.
    entry: Callable[[Sequence[Any]], Awaitable[Entry]]


@dataclass(frozen=True)
class FinalCheckResult:
    """What happened. ``action`` is the state-table row, or ``"ran"`` for a fresh final check."""

    action: str
    outcome: str  # approve / human / revisit
    claim_id: str | None
    reasons: tuple[str, ...] = ()
    posted: bool = False


ALLOWED_BACKEND = CODEX_BACKEND  # msg-12781: the naysayer tier is codex only


def _card_lines(card: dict[str, Any]) -> list[str]:
    """The card's facts, one ``- key: value`` line each in key order; ` and ~ as character
    references (same display, no fence run)."""
    lines = []
    for key in sorted(card):
        value = " ".join(str(card[key]).split()).replace("&", "&amp;")
        value = value.replace("`", "&#96;").replace("~", "&#126;")
        lines.append(f"- {key}: {value}")
    return lines


def human_body(
    *, pr_slug: str, claim_id: str, reasons: Sequence[str], card: dict[str, Any], head_sha: str
) -> str:
    """The COMMENT that hands the PR to the human (D-3: Tier-C ``dispute``, 第 5 条).

    The last line is the final-check marker; the caller's post path adds the ADR marker and puts
    the verdict footer between them, so the marker ends up as the last line above the footer —
    the one place :func:`~.final_check.trusted_fc_markers` reads it.
    """
    lines = [
        f"Naysayer final check for {pr_slug} (after the review-round cap): handing to the human.",
        "",
        f"Reasons: {', '.join(reasons) if reasons else '-'}",
    ]
    lines += _card_lines(card)
    lines += [
        "",
        "The blocking objections and the author's fixes did not settle within the round cap, "
        "and the final check could not confirm them resolved.",
        "ASK: decide whether this PR merges as it stands.",
        "TIER-C: dispute",
        "",
        "VERDICT: COMMENT",
        "",
        render_marker(claim_id=claim_id, outcome=OUTCOME_HUMAN, reasons=reasons, head_sha=head_sha),
    ]
    return "\n".join(lines)


def approve_body(
    *,
    pr_slug: str,
    claim_id: str,
    head_sha: str,
    objection_ids: Sequence[str],
    card: dict[str, Any] | None = None,
) -> str:
    """The final APPROVE. ``card`` (the material's facts: merge-base move, prompt bytes) is
    listed under the checked ids, as on the human card (pinned by
    tests/test_final_check_gate.py::test_advanced_base_without_conflict_reaches_the_model)."""
    lines = [
        f"Naysayer final check for {pr_slug} (after the review-round cap): every open blocking "
        "objection is fixed as its fix_min or fix_cut proposed, the delta adds no other "
        "behaviour, and CI is green.",
        "",
        f"Checked: {', '.join(objection_ids) if objection_ids else '-'}",
        *_card_lines(card or {}),
        "",
        "VERDICT: APPROVE",
        "",
        render_marker(claim_id=claim_id, outcome=OUTCOME_APPROVE, reasons=(), head_sha=head_sha),
    ]
    return "\n".join(lines)


async def run_final_check(
    *,
    pr: str,
    pr_slug: str,
    head_sha: str,
    ci_success: bool,
    gate_login: str,
    store: FinalCheckStore,
    ports: FinalCheckPorts,
) -> FinalCheckResult | None:
    """Run the state table and, when the cap is hit and no claim exists, the final check once.

    Returns ``None`` only for row 5 without the cap: the caller's normal path runs. Pinned step
    by step by tests/test_final_check_driver.py.
    """
    async with store.pr_lock(pr):
        reviews = await ports.fetch_reviews()
        markers = trusted_fc_markers(reviews, gate_login=gate_login)
        entry = await ports.entry(reviews)
        sidecar = await store.read()
        decision = decide_state(
            pr=pr,
            head_sha=head_sha,
            sidecar=sidecar,
            markers=markers,
            latest_verdict_review_id_on_head=entry.latest_verdict_review_id_on_head,
            ci_success=ci_success,
        )
        if decision.action is Action.REVISIT_HUMAN:
            _log(pr, "revisit", decision.claim_id, ())
            return FinalCheckResult("revisit_human", "revisit", decision.claim_id)
        if decision.action is Action.RESTORE_APPROVAL:
            _log(pr, "restore", decision.claim_id, ())
            return FinalCheckResult("restore_approval", OUTCOME_APPROVE, decision.claim_id)
        if decision.action in (Action.REPOST_HUMAN, Action.OVERRIDE_HUMAN):
            assert decision.claim_id is not None
            if decision.recover_head is not None:  # the sidecar lost this claim
                rec = claim_record(
                    claim_id=decision.claim_id, pr=pr, head_sha=decision.recover_head
                )
                await store.append(rec)
            if decision.action is Action.OVERRIDE_HUMAN:
                await store.append(
                    override_record(
                        claim_id=decision.claim_id,
                        reason=decision.reasons[0],
                        card=dict(decision.card),
                    )
                )
            await _post_human(
                ports, pr_slug, decision.claim_id, decision.reasons, dict(decision.card), head_sha
            )
            _log(pr, decision.action.value, decision.claim_id, decision.reasons)
            return FinalCheckResult(
                decision.action.value, OUTCOME_HUMAN, decision.claim_id, decision.reasons, True
            )
        if not entry.start:
            return None

        claim_id = new_claim_id()
        await store.append(claim_record(claim_id=claim_id, pr=pr, head_sha=head_sha))
        material = await ports.prepare()
        if isinstance(material, Refused):
            return await _finish_human(
                store, ports, pr, pr_slug, claim_id, (material.reason,), material.facts, head_sha
            )
        try:
            reply = await ports.call_model(material.system, material.prompt)
        except (ModelUnavailableError, ModelInterruptedError) as exc:
            reason = (
                R_MODEL_UNAVAILABLE
                if isinstance(exc, ModelUnavailableError)
                else R_FINAL_CHECK_INTERRUPTED
            )
            facts = dict(material.facts, model_error=" ".join(str(exc).split())[:200])
            return await _finish_human(
                store, ports, pr, pr_slug, claim_id, (reason,), facts, head_sha
            )
        if reply.backend != ALLOWED_BACKEND:
            facts = dict(material.facts, backend=reply.backend or "unread")
            return await _finish_human(
                store, ports, pr, pr_slug, claim_id, (R_BACKEND_UNVERIFIED,), facts, head_sha
            )
        judgement = judge_output(
            reply.text, objections=material.objections, hunk_refs=material.hunk_refs
        )
        if judgement.outcome != OUTCOME_APPROVE:
            facts = dict(material.facts)
            if judgement.regressions:
                facts["regressions"] = "; ".join(judgement.regressions)[:300]
            return await _finish_human(
                store, ports, pr, pr_slug, claim_id, judgement.reasons, facts, head_sha
            )
        await store.append(
            result_record(
                claim_id=claim_id, outcome=OUTCOME_APPROVE, reasons=(), card=material.facts
            )
        )
        now = await ports.recheck()
        moved = (
            (R_HEAD_MOVED,)
            if now.head_sha != head_sha
            else (R_CI_CHANGED,)
            if not now.ci_success
            else ()
        )
        if moved:
            await store.append(
                override_record(claim_id=claim_id, reason=moved[0], card=material.facts)
            )
            await _post_human(ports, pr_slug, claim_id, moved, dict(material.facts), head_sha)
            _log(pr, "ran", claim_id, moved)
            return FinalCheckResult("ran", OUTCOME_HUMAN, claim_id, moved, True)
        await ports.post(
            OUTCOME_APPROVE,
            approve_body(
                pr_slug=pr_slug,
                claim_id=claim_id,
                head_sha=head_sha,
                objection_ids=[o.obj_id for o in material.objections],
                card=material.facts,
            ),
        )
        _log(pr, "ran", claim_id, ())
        return FinalCheckResult("ran", OUTCOME_APPROVE, claim_id, (), True)


async def _finish_human(
    store: FinalCheckStore,
    ports: FinalCheckPorts,
    pr: str,
    pr_slug: str,
    claim_id: str,
    reasons: Sequence[str],
    facts: dict[str, Any],
    head_sha: str,
) -> FinalCheckResult:
    """``fc_result{human}`` first, then the post (v6 §1: the decision is durable before it is
    delivered, so a crash between them is row 2 on the next visit)."""
    await store.append(
        result_record(claim_id=claim_id, outcome=OUTCOME_HUMAN, reasons=reasons, card=facts)
    )
    await _post_human(ports, pr_slug, claim_id, reasons, facts, head_sha)
    _log(pr, "ran", claim_id, tuple(reasons))
    return FinalCheckResult("ran", OUTCOME_HUMAN, claim_id, tuple(reasons), True)


async def _post_human(
    ports: FinalCheckPorts,
    pr_slug: str,
    claim_id: str,
    reasons: Sequence[str],
    card: dict[str, Any],
    head_sha: str,
) -> None:
    await ports.post(
        OUTCOME_HUMAN,
        human_body(
            pr_slug=pr_slug, claim_id=claim_id, reasons=reasons, card=card, head_sha=head_sha
        ),
    )


def _log(pr: str, step: str, claim_id: str | None, reasons: Sequence[str]) -> None:
    """The auxiliary log line (v7 §1); the tally's source of truth is GitHub + the sidecar."""
    logger.info(
        "naysayer final_check pr=%s step=%s claim=%s reasons=%s",
        pr,
        step,
        claim_id or "-",
        ",".join(reasons) or "-",
    )


__all__ = [
    "ALLOWED_BACKEND",
    "Entry",
    "FinalCheckPorts",
    "FinalCheckResult",
    "HeadCi",
    "ModelInterruptedError",
    "ModelReply",
    "ModelUnavailableError",
    "Prepared",
    "Refused",
    "approve_body",
    "human_body",
    "run_final_check",
]
