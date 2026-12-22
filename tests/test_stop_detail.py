"""PR-A of T-naysayer-go-to-implementer-stalls-without-stop-record: the stop-detail tables.

Design: msg-11624 D1 / D7, msg-11626 (the ``human`` details and the D3 table), msg-13034 §2
(``no_handoff_to_human``'s two details), msg-13117 A1 / A2 and msg-13119 (``claim_refused``;
coverage by set equality, not a count).
"""

from __future__ import annotations

import ast
import re
from collections import Counter
from pathlib import Path

import pytest

from spirrow_mindwire.conductor.core import StopDetail, StopReason
from spirrow_mindwire.conductor.head_skip import CLAIM_REFUSED_STOP_REASON, TERMINAL_STOP_REASONS
from spirrow_mindwire.conductor.stop_detail import (
    _ROWS,
    DETAILS_BY_REASON,
    NOTICE_POLICY,
    NoticePolicy,
    resolve_stop_detail,
)
from spirrow_mindwire.conductor.stop_kind import STOP_KIND_BY_STOP_REASON

_REPO = Path(__file__).resolve().parents[1]
_CORE = _REPO / "src" / "spirrow_mindwire" / "conductor" / "core.py"


def test_every_reason_has_details() -> None:
    assert set(DETAILS_BY_REASON) == set(StopReason)
    assert all(DETAILS_BY_REASON[reason] for reason in StopReason)


def test_every_detail_belongs_to_exactly_one_reason() -> None:
    owners = Counter(d for details in DETAILS_BY_REASON.values() for d in details)
    assert set(owners) == set(StopDetail)
    assert {d for d, n in owners.items() if n != 1} == set()


def test_notice_policy_covers_every_detail_once() -> None:
    rows = Counter(d for details in _ROWS.values() for d in details)
    assert {d for d, n in rows.items() if n != 1} == set()
    assert set(NOTICE_POLICY) == set(StopDetail)
    # Every reason is covered by the policy through its details (msg-13119 A1).
    assert {r for r, ds in DETAILS_BY_REASON.items() if ds <= set(NOTICE_POLICY)} == set(StopReason)


def test_details_match_the_wrapper_token_rule() -> None:
    # msg-11624 D1: the wrapper copies ``detail=`` only when it matches this.
    assert all(re.fullmatch(r"[a-z_]{1,40}", d.value) for d in StopDetail)


def test_amended_rows() -> None:
    # msg-13117 A1 / A2: claim_refused is its own reason, retried, not noticed.
    assert DETAILS_BY_REASON[StopReason.NO_PROGRESS] == {StopDetail.DISPATCHED_SILENT}
    assert DETAILS_BY_REASON[StopReason.CLAIM_REFUSED] == {StopDetail.CLAIM_REFUSED}
    assert NOTICE_POLICY[StopDetail.CLAIM_REFUSED] is NoticePolicy.RETRY_EVENT_ONLY
    assert "spawn_claim_refused" not in {d.value for d in StopDetail}
    # msg-13034 §2: the two no_handoff details.
    assert DETAILS_BY_REASON[StopReason.NO_HANDOFF] == {StopDetail.MISSING, StopDetail.MALFORMED}
    # msg-11626: the six human details are all there.
    assert {
        StopDetail.EXPLICIT_HUMAN,
        StopDetail.GUARD_I_REDIRECT,
        StopDetail.SPAWN_GAVE_UP,
        StopDetail.RUN_TIMEOUT,
        StopDetail.LAUNCH_STAND_DOWN,
        StopDetail.DISPATCH_PARKED,
    } <= DETAILS_BY_REASON[StopReason.HUMAN]
    assert NOTICE_POLICY[StopDetail.GO_GATE] is NoticePolicy.EXISTING_POST


def test_single_detail_reason_takes_its_detail() -> None:
    assert resolve_stop_detail(StopReason.HOLD, None) is StopDetail.HOLD
    # A computed reason (``_gate_stop_reason``: HUMAN -> SETTLED) keeps the hint of the HUMAN
    # branch; the single-detail reason ignores it.
    assert resolve_stop_detail(StopReason.SETTLED, StopDetail.GATE_POST_TO_HUMAN) is (
        StopDetail.SETTLED
    )


def test_multi_detail_reason_requires_a_member() -> None:
    with pytest.raises(ValueError):
        resolve_stop_detail(StopReason.HUMAN, None)
    with pytest.raises(ValueError):
        resolve_stop_detail(StopReason.NO_HANDOFF, StopDetail.EXPLICIT_HUMAN)
    assert resolve_stop_detail(StopReason.HUMAN, StopDetail.GUARD_I_REDIRECT) is (
        StopDetail.GUARD_I_REDIRECT
    )


def test_go_gate_receivers() -> None:
    assert StopReason.GO_GATE.value == "go_gate_to_human"
    assert STOP_KIND_BY_STOP_REASON[StopReason.GO_GATE] is None
    # D7's head_skip TERMINAL entry is held back: TERMINAL_STOP_REASONS must equal the stall
    # ledger's MACHINE_PARKS, and an approval wait is not a machine stall (open design question).
    assert "go_gate_to_human" not in TERMINAL_STOP_REASONS
    assert CLAIM_REFUSED_STOP_REASON not in TERMINAL_STOP_REASONS


def _reason_args(call: ast.Call) -> list[ast.expr]:
    return list(call.args[1:2]) + [k.value for k in call.keywords if k.arg == "reason"]


def test_every_stop_call_that_can_be_human_or_no_handoff_names_a_detail() -> None:
    """A ``_stop`` call whose reason is ``HUMAN`` / ``NO_HANDOFF`` — or a computed reason that can
    be either — must pass ``detail=``; without it :func:`resolve_stop_detail` raises at run time.
    Reasons spelled as a single-detail member literal need none."""
    tree = ast.parse(_CORE.read_text(encoding="utf-8"))
    single = {f"StopReason.{r.name}" for r in StopReason if len(DETAILS_BY_REASON[r]) == 1}
    missing: list[int] = []
    seen = 0
    for node in ast.walk(tree):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_stop"
        ):
            continue
        seen += 1
        (reason,) = _reason_args(node)
        if ast.unparse(reason) in single:
            continue
        if not any(k.arg == "detail" for k in node.keywords):
            missing.append(node.lineno)
    assert seen > 20
    assert missing == []
