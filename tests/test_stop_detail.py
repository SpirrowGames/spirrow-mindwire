"""Exhaustive pins for :mod:`spirrow_mindwire.conductor.stop_detail` (msg-11624 D1, msg-11626 D3,
msg-13117 A1/A2, msg-13119)."""

from __future__ import annotations

import logging
from types import SimpleNamespace

import pytest

from spirrow_mindwire.conductor.core import Conductor, StopReason
from spirrow_mindwire.conductor.head_skip import TERMINAL_STOP_REASONS
from spirrow_mindwire.conductor.stop_detail import (
    DETAIL_TOKEN_RE,
    DETAILS_BY_REASON,
    NOTICE_POLICY,
    RELAY_POST_FAILED,
    NoticePolicy,
    StopDetail,
    default_detail,
)


def test_every_reason_has_details() -> None:
    # Set equality, not a count (Obj-14-2).
    assert set(DETAILS_BY_REASON) == set(StopReason)
    assert all(DETAILS_BY_REASON[r] for r in StopReason)


def test_every_detail_belongs_to_exactly_one_reason() -> None:
    seen: list[StopDetail] = [d for ds in DETAILS_BY_REASON.values() for d in ds]
    assert len(seen) == len(set(seen))
    assert set(seen) == set(StopDetail)


def test_every_detail_has_exactly_one_policy_row() -> None:
    # A dict key appears once, so "one row" reduces to full coverage; the reasons covered by the
    # policy must also equal set(StopReason) (msg-13119 A1).
    assert set(NOTICE_POLICY) == set(StopDetail)
    covered = {r for r, ds in DETAILS_BY_REASON.items() if ds <= set(NOTICE_POLICY)}
    assert covered == set(StopReason)
    assert set(NOTICE_POLICY.values()) == set(NoticePolicy)


def test_amended_rows() -> None:
    # msg-13117 A1 / A2.
    assert DETAILS_BY_REASON[StopReason.NO_PROGRESS] == {StopDetail.DISPATCHED_SILENT}
    assert DETAILS_BY_REASON[StopReason.CLAIM_REFUSED] == {StopDetail.CLAIM_REFUSED}
    assert NOTICE_POLICY[StopDetail.CLAIM_REFUSED] is NoticePolicy.RETRY_EVENT_ONLY
    assert "spawn_claim_refused" not in {d.value for d in StopDetail}
    # msg-13034 §2 (4b).
    assert DETAILS_BY_REASON[StopReason.NO_HANDOFF] == {StopDetail.MISSING, StopDetail.MALFORMED}
    # msg-11626 D1: six human details, plus the two PR-gate details of msg-13200.
    assert len(DETAILS_BY_REASON[StopReason.HUMAN]) == 8


def test_default_detail_only_for_single_detail_reasons() -> None:
    assert default_detail(StopReason.HUMAN) is None
    assert default_detail(StopReason.NO_HANDOFF) is None
    assert default_detail(StopReason.CLAIM_REFUSED) is StopDetail.CLAIM_REFUSED
    assert default_detail(StopReason.NO_PROGRESS) is StopDetail.DISPATCHED_SILENT


def test_tokens_match_the_wrapper_rule() -> None:
    for d in StopDetail:
        assert DETAIL_TOKEN_RE.fullmatch(d.value), d
    assert DETAIL_TOKEN_RE.fullmatch(RELAY_POST_FAILED)
    assert RELAY_POST_FAILED not in {d.value for d in StopDetail}


def test_go_gate_is_terminal_and_claim_refused_is_not() -> None:
    assert StopReason.GO_GATE.value == "go_gate_to_human"
    assert StopReason.GO_GATE.value in TERMINAL_STOP_REASONS
    assert StopReason.CLAIM_REFUSED.value not in TERMINAL_STOP_REASONS


def test_go_gate_detail_and_policy() -> None:
    # The approval notice is the reason PERSON_TERMINAL_STOP_REASONS exists (PR #735 gate round 1).
    assert default_detail(StopReason.GO_GATE) is StopDetail.GO_GATE_TO_HUMAN
    assert DETAILS_BY_REASON[StopReason.GO_GATE] == {StopDetail.GO_GATE_TO_HUMAN}
    assert NOTICE_POLICY[StopDetail.GO_GATE_TO_HUMAN] is NoticePolicy.EXISTING_POST


def test_pr_gate_details_and_policy() -> None:
    # msg-13200 / msg-13209: posted-then-stopped is HEAD_EXPLAINS, silent is NEW_NOTICE.
    human = DETAILS_BY_REASON[StopReason.HUMAN]
    assert StopDetail.PR_GATE_ESCALATED in human
    assert StopDetail.PR_GATE_UNROUTED in human
    assert NOTICE_POLICY[StopDetail.PR_GATE_ESCALATED] is NoticePolicy.HEAD_EXPLAINS
    assert NOTICE_POLICY[StopDetail.PR_GATE_UNROUTED] is NoticePolicy.NEW_NOTICE


def _stop_line(caplog: pytest.LogCaptureFixture, reason: StopReason, **kw: object) -> str:
    stub = SimpleNamespace(_resume_notice_delivered=False, _record_stop_row=lambda *_a: None)
    with caplog.at_level(logging.INFO):
        Conductor._stop(stub, 1, reason, "m-1", 0, 0, **kw)  # type: ignore[arg-type]
    (line,) = [r.getMessage() for r in caplog.records if "conductor stopped:" in r.getMessage()]
    return line


def test_stop_writes_default_detail(caplog: pytest.LogCaptureFixture) -> None:
    line = _stop_line(caplog, StopReason.ROUND_CAP)
    assert "detail=round_cap" in line.split()


def test_stop_writes_explicit_detail(caplog: pytest.LogCaptureFixture) -> None:
    line = _stop_line(caplog, StopReason.HUMAN, detail="spawn_gave_up")
    assert "detail=spawn_gave_up" in line.split()


def test_stop_without_detail_on_human_raises() -> None:
    # msg-13235 round 2: every ``human`` caller passes its detail, so omitting it is an error.
    stub = SimpleNamespace(_resume_notice_delivered=False)
    with pytest.raises(ValueError):
        Conductor._stop(stub, 1, StopReason.HUMAN, "m-1", 0, 0)  # type: ignore[arg-type]


def test_stop_rejects_detail_of_another_reason() -> None:
    stub = SimpleNamespace(_resume_notice_delivered=False)
    with pytest.raises(ValueError):
        Conductor._stop(stub, 1, StopReason.HUMAN, "m-1", 0, 0, detail="round_cap")  # type: ignore[arg-type]
