"""PR-B of T-tierc-declaration-structured-field: G1 / ``TIER_C_CONFLICT`` read body OR field.

Design: Bohr msg-12094 §B / §C (PR-B) and §E-1..3, §E-6; human ruling msg-12438 (OR, the body
scan is not narrowed).
"""

from __future__ import annotations

import logging
from collections.abc import Sequence
from typing import Any

import pytest

from spirrow_mindwire.conductor.control_block import (
    FieldState,
    effective_tier_c,
    field_declares,
    field_state,
)
from spirrow_mindwire.conductor.handoff import (
    OperatorFault,
    resolve_handoff,
    resolve_head_handoff,
)
from spirrow_mindwire.conductor.tier_c_segment import SegmentScan, scan_tier_c_segment

DECLARED = {"v": 1, "labels": ["cost"], "ask": None, "security_basis": None}
CHECKED_NONE = {"v": 1, "labels": [], "ask": None, "security_basis": None}
UNREADABLE = [
    {"v": 2, "labels": ["cost"], "ask": None, "security_basis": None},  # unknown version
    {"v": 1, "labels": [], "ask": "ASK: x", "security_basis": None},  # [] with an ask
    {"v": 1, "labels": "cost", "ask": None, "security_basis": None},  # wrong type
    "not-a-mapping",
]

BODY_DECL = "work\nTIER-C: cost\nNEXT: human\n"
BODY_PLAIN = "work\nNEXT: Bohr\n"
FENCED_EXAMPLE = "例:\n```\nTIER-C: irreversible\nNEXT: human\n```\nNEXT: Bohr\n"


def test_field_states_for_g1() -> None:
    assert field_state(DECLARED) is FieldState.DECLARED
    assert field_declares(DECLARED)
    assert not field_declares(CHECKED_NONE)
    assert not field_declares(None)
    for bad in UNREADABLE:
        assert field_state(bad) is FieldState.UNREADABLE
        assert field_declares(bad)


def test_unreadable_is_logged_as_error(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.ERROR):
        assert field_declares(UNREADABLE[0], msg_id="msg-1")
    assert any("msg-1" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)


@pytest.mark.parametrize("bad", UNREADABLE)
def test_unreadable_field_logged_beside_a_declaring_body(
    bad: object, caplog: pytest.LogCaptureFixture
) -> None:
    """PR #774 gate round 1: a declaring body does not hide an unreadable field's error."""
    msg = {"msg_id": "msg-7", "author": "Bohr", "content": BODY_DECL, "tier_c": bad}
    with caplog.at_level(logging.ERROR):
        assert effective_tier_c(msg) is True
    assert any("msg-7" in r.getMessage() and r.levelno == logging.ERROR for r in caplog.records)


@pytest.mark.parametrize(
    ("body", "field", "expected"),
    [
        (BODY_DECL, None, True),  # body only
        (BODY_PLAIN, DECLARED, True),  # field only
        (BODY_DECL, DECLARED, True),  # both
        (BODY_PLAIN, None, False),  # neither
        (BODY_DECL, CHECKED_NONE, True),  # checked-none never cancels the body
        (BODY_PLAIN, CHECKED_NONE, False),
        (FENCED_EXAMPLE, None, True),  # §E-6: fenced example still closes
    ]
    + [(BODY_PLAIN, bad, True) for bad in UNREADABLE],
)
def test_effective_tier_c_combinations(body: str, field: object, expected: bool) -> None:
    msg = {"msg_id": "msg-1", "author": "Bohr", "content": body, "tier_c": field}
    assert effective_tier_c(msg) is expected


def _scan(messages: Sequence[dict[str, Any]]) -> SegmentScan:
    return scan_tier_c_segment(
        messages, is_human=lambda a: a.casefold() == "human", role_of=lambda _a: None
    )


@pytest.mark.parametrize(
    ("body", "field", "closed"),
    [
        (BODY_DECL, None, True),
        (BODY_PLAIN, DECLARED, True),
        (BODY_DECL, DECLARED, True),
        (BODY_PLAIN, None, False),
        (BODY_PLAIN, CHECKED_NONE, False),
        (BODY_DECL, CHECKED_NONE, True),
    ]
    + [(BODY_PLAIN, bad, True) for bad in UNREADABLE],
)
def test_g1_segment_combinations(body: str, field: object, closed: bool) -> None:
    msgs: list[dict[str, Any]] = [
        {"msg_id": "msg-2", "author": "Bohr", "content": body, "tier_c": field}
    ]
    scan = _scan(msgs)
    assert scan.declares_tier_c is closed
    assert scan.open_declarations == (("msg-2",) if closed else ())


def test_g1_field_less_messages_unchanged() -> None:
    """§E-3: a message with no ``tier_c`` key reads exactly as before."""
    msgs: list[dict[str, Any]] = [
        {"msg_id": "msg-1", "author": "Bohr", "content": BODY_DECL},
        {"msg_id": "msg-2", "author": "Einstein", "content": BODY_PLAIN},
    ]
    assert _scan(msgs).open_declarations == ("msg-1",)


def test_g1_human_boundary_still_resets_a_field_declaration() -> None:
    """§E-5: the human post is still the only reset boundary."""
    msgs: list[dict[str, Any]] = [
        {"msg_id": "msg-1", "author": "Bohr", "content": BODY_PLAIN, "tier_c": DECLARED},
        {"msg_id": "msg-2", "author": "human", "content": BODY_PLAIN},
        {"msg_id": "msg-3", "author": "Bohr", "content": BODY_PLAIN},
    ]
    scan = _scan(msgs)
    assert scan.open_declarations == ()
    assert scan.boundary_msg_id == "msg-2"


HUMAN_TASK = "x\nHUMAN-TASK: do the thing\nTIER-C-CHECK: none\nNEXT: human\n"
HUMAN_TASK_DECL = "x\nTIER-C: cost\nHUMAN-TASK: do the thing\nTIER-C-CHECK: none\nNEXT: human\n"


@pytest.mark.parametrize(
    ("body", "field", "conflict"),
    [
        (HUMAN_TASK_DECL, None, True),  # body only
        (HUMAN_TASK, DECLARED, True),  # field only
        (HUMAN_TASK_DECL, DECLARED, True),  # both
        (HUMAN_TASK, None, False),  # neither
        (HUMAN_TASK, CHECKED_NONE, False),
    ]
    + [(HUMAN_TASK, bad, True) for bad in UNREADABLE],
)
def test_human_task_conflict_combinations(body: str, field: object, conflict: bool) -> None:
    handoff = resolve_handoff(body, {}, tier_c=field)
    if conflict:
        assert handoff.operator_fault is OperatorFault.TIER_C_CONFLICT
    else:
        assert handoff.operator_fault is None
        assert handoff.operator_task == "do the thing"


def test_head_handoff_forwards_the_stored_field() -> None:
    latest = {"msg_id": "msg-9", "author": "Bohr", "content": HUMAN_TASK, "tier_c": DECLARED}
    assert resolve_head_handoff(latest, {}).operator_fault is OperatorFault.TIER_C_CONFLICT
    del latest["tier_c"]
    assert resolve_head_handoff(latest, {}).operator_fault is None


def test_head_handoff_logs_the_unreadable_field_with_its_msg_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """PR #774 gate round 1 advisory: the operator path keeps the message identity."""
    latest = {"msg_id": "msg-9", "author": "Bohr", "content": HUMAN_TASK, "tier_c": UNREADABLE[0]}
    with caplog.at_level(logging.ERROR):
        assert resolve_head_handoff(latest, {}).operator_fault is OperatorFault.TIER_C_CONFLICT
    errors = [
        r.getMessage()
        for r in caplog.records
        if r.levelno == logging.ERROR and r.name == "spirrow_mindwire.conductor.control_block"
    ]
    assert errors and all("msg-9" in m and "<no msg_id>" not in m for m in errors)
