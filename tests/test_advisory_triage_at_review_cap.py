"""T-advisory-triage-text-at-review-cap v0.2 (Bohr msg-15080 / msg-15082, Einstein go).

On the review-cap round an advisory-only APPROVE must not tell the implementer to push a fix: a
push there becomes the final check and goes to the human as ``changed_after_approve``. The gate
marks such an outcome ``PrReviewOutcome.at_review_cap`` and the relay appends
:data:`ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP` instead of the pre-cap text. Whenever the cap
round is not reached or cannot be told (cap off, shadow, a re-emit, or — with a cap above 1 only —
an empty, possibly unreadable, review list), the flag stays ``False`` and the pre-cap text is kept
byte for byte. With cap 1 the newly judged verdict is itself the cap round, so an empty history
still yields ``True``.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path

import pytest
from test_final_check_gate import (
    GATE,
    L,
    _approve_answer,
    _driver,
    _GitHub,
    _Lexora,
    _outbox,
    _post,
    _pr,
    codex_backend,  # noqa: F401 - fixture
)
from test_relay_route import _ADVISORY, _IMPL, _outcome, _relay, _ThreadMcp

from spirrow_mindwire.conductor.gate_records import (
    ADVISORY_SELF_TRIAGE_INSTRUCTION,
    ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP,
    is_merge_self_relay,
    is_merge_wait_relay,
    prior_advisory_approvals,
)
from spirrow_mindwire.conductor.handoff import parse_next_token
from spirrow_mindwire.github.client import CiState, CiStatus, ReviewEvent, ReviewInfo
from spirrow_mindwire.github.reviews import parse_verdict_footer
from spirrow_mindwire.naysayer.pr_review import (
    NaysayerPrReviewDriver,
    ObjectionParse,
    parse_objections,
)

pytestmark = pytest.mark.anyio

_SENTINEL = "<!-- mindwire:objections v1 -->"


# ---- the gate: when is an outcome at the review cap ------------------------------------------ #


def _content_driver(
    gh: _GitHub, *, cap: int, prior_verdicts: int, shadow: bool = False
) -> NaysayerPrReviewDriver:
    """A content-review driver (no final check) whose PR carries ``prior_verdicts`` RC reviews."""
    gh.reviews = gh.reviews[:prior_verdicts]
    return NaysayerPrReviewDriver(
        lexora=_Lexora("fine\n\nVERDICT: APPROVE"),
        github=gh,  # type: ignore[arg-type]
        max_review_rounds=cap,
        review_login=GATE,
        shadow=shadow,
    )


async def test_cap_round_content_approve_is_at_cap(codex_backend: list[str]) -> None:  # noqa: F811
    # The minimal positive case: cap 2, one prior verdict → this review is round 2 of 2.
    outcome = await _content_driver(_GitHub(), cap=2, prior_verdicts=1).review(
        _pr(), post_critique=_post
    )
    assert outcome.verdict is ReviewEvent.APPROVE
    assert outcome.at_review_cap is True


async def test_pre_cap_round_is_not_at_cap(codex_backend: list[str]) -> None:  # noqa: F811
    outcome = await _content_driver(_GitHub(), cap=3, prior_verdicts=1).review(
        _pr(), post_critique=_post
    )
    assert outcome.verdict is ReviewEvent.APPROVE
    assert outcome.at_review_cap is False


async def test_cap_disabled_is_not_at_cap(codex_backend: list[str]) -> None:  # noqa: F811
    outcome = await _content_driver(_GitHub(), cap=0, prior_verdicts=1).review(
        _pr(), post_critique=_post
    )
    assert outcome.at_review_cap is False


async def test_shadow_is_not_at_cap(codex_backend: list[str]) -> None:  # noqa: F811
    outcome = await _content_driver(_GitHub(), cap=2, prior_verdicts=1, shadow=True).review(
        _pr(), post_critique=_post
    )
    assert outcome.at_review_cap is False


async def test_cap_one_with_a_truly_empty_review_list_is_at_cap(
    codex_backend: list[str],  # noqa: F811
) -> None:
    # Cap 1: the verdict judged now is round 1, so it is the cap round (PR #786 gate round 1).
    outcome = await _content_driver(_GitHub(), cap=1, prior_verdicts=0).review(
        _pr(), post_critique=_post
    )
    assert outcome.verdict is ReviewEvent.APPROVE
    assert outcome.at_review_cap is True


class _UnreadableReviewsGitHub(_GitHub):
    """``fetch_pr_reviews`` is fail-soft in production: any read failure returns ``[]``."""

    def __init__(self) -> None:
        super().__init__()
        self.reads = 0

    async def fetch_pr_reviews(self, pr):  # type: ignore[no-untyped-def]
        self.reads += 1
        return []  # the PR really has prior verdicts; the read failed and came back empty


async def _unreadable_review(cap: int):  # type: ignore[no-untyped-def]
    gh = _UnreadableReviewsGitHub()
    driver = NaysayerPrReviewDriver(
        lexora=_Lexora("fine\n\nVERDICT: APPROVE"),
        github=gh,  # type: ignore[arg-type]
        max_review_rounds=cap,
        review_login=GATE,
    )
    outcome = await driver.review(_pr(), post_critique=_post)
    assert gh.reads == 1
    assert outcome.verdict is ReviewEvent.APPROVE
    return outcome


async def test_cap_one_with_an_unreadable_review_list_is_at_cap(
    codex_backend: list[str],  # noqa: F811
) -> None:
    # A failed read can only under-count; at cap 1 the current verdict alone reaches the cap.
    assert (await _unreadable_review(1)).at_review_cap is True


async def test_cap_two_with_an_unreadable_review_list_is_not_at_cap(
    codex_backend: list[str],  # noqa: F811
) -> None:
    # Cap above 1: the under-count keeps the pre-cap text (msg-15044: undeterminable -> current).
    assert (await _unreadable_review(2)).at_review_cap is False


async def test_final_check_fresh_approve_is_at_cap_and_its_restore_is_not(
    tmp_path: Path,
    codex_backend: list[str],  # noqa: F811
) -> None:
    gh, lx, outbox = _GitHub(), _Lexora(_approve_answer()), _outbox(tmp_path)
    driver = _driver(gh, lx, outbox)
    fresh = await driver.review(_pr(), post_critique=_post)
    assert fresh.verdict is ReviewEvent.APPROVE and fresh.principles_version is not None
    assert fresh.at_review_cap is True
    restored = await driver.review(_pr(), post_critique=_post)  # same head: re-emitted
    assert restored.verdict is ReviewEvent.APPROVE and restored.principles_version is None
    assert restored.at_review_cap is False


async def test_final_check_head_unchanged_skip_is_not_at_cap(
    tmp_path: Path,
    codex_backend: list[str],  # noqa: F811
) -> None:
    # H = L and L is APPROVED: the prior APPROVE is re-shown through the head-unchanged skip.
    gh = _GitHub(l_state="APPROVED")
    gh.ci = CiStatus(CiState.SUCCESS, L, [])
    lx = _Lexora(_approve_answer())
    outcome = await _driver(gh, lx, _outbox(tmp_path, event="APPROVE")).review(
        _pr(), post_critique=_post
    )
    assert outcome.skipped_head_unchanged is True and lx.calls == []
    assert outcome.at_review_cap is False


async def test_content_cap_escalation_comment_is_not_at_cap(
    codex_backend: list[str],  # noqa: F811
) -> None:
    gh = _GitHub()
    gh.reviews = [
        ReviewInfo(GATE, "CHANGES_REQUESTED", f"{i:040d}", f"2026-12-0{i + 1}T00:00:00Z")
        for i in range(2)
    ]
    driver = NaysayerPrReviewDriver(
        lexora=_Lexora("fine\n\nVERDICT: APPROVE"),
        github=gh,  # type: ignore[arg-type]
        max_review_rounds=2,
        review_login=GATE,
    )
    outcome = await driver.review(_pr(), post_critique=_post)
    assert outcome.rounds_capped is True and outcome.verdict is ReviewEvent.COMMENT
    assert outcome.at_review_cap is False


# ---- the relay: which text is appended -------------------------------------------------------- #


async def test_at_cap_relay_carries_the_cap_text_and_not_the_pre_cap_text() -> None:
    outcome = replace(_outcome(ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1"), at_review_cap=True)
    relay = await _relay(_ThreadMcp(), outcome)
    body: str = relay["content"]
    assert body.endswith(f"{ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP}\n\nNEXT: {_IMPL}")
    assert ADVISORY_SELF_TRIAGE_INSTRUCTION not in body


async def test_pre_cap_relay_is_unchanged() -> None:
    relay = await _relay(_ThreadMcp(), _outcome(ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1"))
    body: str = relay["content"]
    assert body.endswith(f"{ADVISORY_SELF_TRIAGE_INSTRUCTION}\n\nNEXT: {_IMPL}")
    assert ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP not in body


async def test_cap_flag_does_not_change_the_route_or_what_the_relay_parses_as() -> None:
    for objections in (_ADVISORY, "[]", None):
        plain = _outcome(ReviewEvent.APPROVE, objections, "aaaaaaa1")
        capped = replace(plain, at_review_cap=True)
        a = await _relay(_ThreadMcp(), plain)
        b = await _relay(_ThreadMcp(), capped)
        assert a["route"] is b["route"]
        assert parse_objections(b["content"]).status is parse_objections(plain.body).status
        assert prior_advisory_approvals([("x", b["content"])], "o/r#7") == prior_advisory_approvals(
            [("x", a["content"])], "o/r#7"
        )


def test_cap_instruction_is_inert_to_relay_readers() -> None:
    instr = ADVISORY_SELF_TRIAGE_INSTRUCTION_AT_CAP
    assert "\n" not in instr
    assert parse_next_token(instr) is None
    assert not is_merge_wait_relay(instr)
    assert not is_merge_self_relay(instr)
    assert parse_verdict_footer(instr) is None
    assert parse_objections(instr).status is ObjectionParse.MISSING
    assert _SENTINEL not in instr
    assert "NEXT: pr-review" in instr
    # It forbids the push outright, and the pre-cap "直して push する" sentence is absent.
    assert "この PR にはもう push しないこと" in instr
    assert "直して push する" not in instr
