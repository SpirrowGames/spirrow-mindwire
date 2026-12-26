"""D-3b decision table (msg-12901, rev.5 order): every row, first match wins."""

from __future__ import annotations

from typing import Any

import pytest

from spirrow_mindwire.decider.etiquette_backend import BackendCheck, BackendRefusal
from spirrow_mindwire.decider.etiquette_runner import StageOutcome
from spirrow_mindwire.decider.etiquette_table import EtiquetteAction, after_stage, precheck
from spirrow_mindwire.decider.etiquette_verdict import CheckedReply, EtiquetteVerdict

OK = BackendCheck(None, "light", "vllm")


def _pre(**kw: Any) -> Any:
    base: dict[str, Any] = {
        "first_stage_confirmed_to_human": True,
        "head": "ASK: x\nTIER-C: goal\nNEXT: human",
        "etiquette_mode": "shadow",
        "canonical_available": True,
        "halted": False,
        "tier_usable": True,
    }
    base.update(kw)
    return precheck(**base)


def test_all_preconditions_met_calls_the_stage() -> None:
    assert _pre() is None


def test_row1_first_stage_not_confirmed() -> None:
    d = _pre(first_stage_confirmed_to_human=False, etiquette_mode="off")
    assert (d.row, d.called) == (1, False)


@pytest.mark.parametrize(
    ("head", "reason", "retry"),
    [
        ("HUMAN-TASK: do x\nTIER-C-CHECK: none\nNEXT: human", "human_task", False),
        ("RETRY: abc\nNEXT: human", "retry", True),
        ("ASK: x\nTIER-C: unsure:goal?\nNEXT: human", "unsure_goal", False),
    ],
)
def test_row2_does_not_depend_on_preconditions(head: str, reason: str, retry: bool) -> None:
    d = _pre(head=head, etiquette_mode="off", canonical_available=False, halted=True)
    assert (d.row, d.reason, d.retry, d.called) == (2, reason, retry, False)
    assert d.action is EtiquetteAction.DELIVER


@pytest.mark.parametrize(
    ("kw", "reason"),
    [
        ({"etiquette_mode": "off"}, "etiquette_off"),
        ({"canonical_available": False}, "canonical_unavailable"),
        ({"halted": True}, "halted"),
        ({"tier_usable": False}, "tier_unusable"),
    ],
)
def test_row3_preconditions(kw: dict[str, Any], reason: str) -> None:
    d = _pre(**kw)
    assert (d.row, d.reason, d.called, d.action) == (3, reason, False, EtiquetteAction.DELIVER)


def _reply(v: EtiquetteVerdict) -> CheckedReply:
    return CheckedReply(v, "r", "s") if v is EtiquetteVerdict.VIOLATES else CheckedReply(v)


@pytest.mark.parametrize(
    "outcome",
    [
        StageOutcome(deadline_passed=True),
        StageOutcome(error="boom"),
        StageOutcome(reply=_reply(EtiquetteVerdict.VIOLATES), backend=None),
        StageOutcome(
            reply=_reply(EtiquetteVerdict.VIOLATES),
            backend=BackendCheck(BackendRefusal.NAME_MISMATCH),
        ),
        StageOutcome(reply=_reply(EtiquetteVerdict.UNJUDGEABLE), backend=OK),
        StageOutcome(reply=None, backend=OK),
    ],
)
def test_row4_delivers(outcome: StageOutcome) -> None:
    d = after_stage(outcome, tierc_mode="bounce", etiquette_mode="bounce")
    assert (d.row, d.action) == (4, EtiquetteAction.DELIVER)


@pytest.mark.parametrize(
    ("tierc_mode", "etiquette_mode", "action"),
    [
        ("bounce", "bounce", EtiquetteAction.BOUNCE),
        ("bounce", "shadow", EtiquetteAction.DELIVER),
        ("shadow", "bounce", EtiquetteAction.DELIVER),
        ("annotate", "bounce", EtiquetteAction.DELIVER),
    ],
)
def test_row5_bounce_needs_both_modes(
    tierc_mode: str, etiquette_mode: str, action: EtiquetteAction
) -> None:
    out = StageOutcome(reply=_reply(EtiquetteVerdict.VIOLATES), backend=OK)
    d = after_stage(out, tierc_mode=tierc_mode, etiquette_mode=etiquette_mode)
    assert (d.row, d.action) == (5, action)


def test_row6_conforms_delivers() -> None:
    out = StageOutcome(reply=_reply(EtiquetteVerdict.CONFORMS), backend=OK)
    d = after_stage(out, tierc_mode="bounce", etiquette_mode="bounce")
    assert (d.row, d.action) == (6, EtiquetteAction.DELIVER)
