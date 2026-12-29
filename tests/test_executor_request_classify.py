"""classify_request_row (ADR-2026-10-09-23 unit 4c-3c, Bohr msg-15107 Obj-3-2)."""

from __future__ import annotations

import logging
from typing import Any

import pytest

from spirrow_mindwire.executor_pool.request_classify import (
    REJECT_MALFORMED,
    REJECT_UNSUPPORTED_ROLE,
    classify_request_row,
)


def _row(**over: Any) -> dict[str, Any]:
    payload = {"role": "implementer", "handoff_msg_id": "msg-1", "prompt": "do the work"}
    payload.update(over.pop("payload", {}))
    row: dict[str, Any] = {
        "id": "r1",
        "project": "spirrow-playproof",
        "thread_id": "T-x",
        "tag": "executor/v1",
        "payload": payload,
    }
    row.update(over)
    return row


@pytest.mark.parametrize(
    "row",
    [
        None,
        [],
        "r1",
        {"payload": {"role": "implementer"}},
        _row(id=None),
        _row(id=7),
        _row(id=""),
        _row(id="a/b"),
        _row(id="x" * 129),
    ],
    ids=["none", "list", "str", "no-id", "id-null", "id-int", "id-empty", "id-slash", "id-long"],
)
def test_unusable_id_is_ignored(row: Any, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    v = classify_request_row(row)
    assert v.action == "ignore"
    assert v.request_id is None and v.reason is None and v.request is None
    assert caplog.records == []  # pure: logging an ignore is the caller's job


@pytest.mark.parametrize(
    "row",
    [
        _row(payload={"role": "reviewer"}),
        {"id": "r1", "payload": {"role": "reviewer"}},  # reviewer, no prompt, nothing else
        {"id": "r1", "payload": {}},
        {"id": "r1"},
        {"id": "r1", "payload": "x"},
        _row(payload={"role": None}),
        _row(payload={"role": "Implementer"}),
    ],
    ids=["reviewer", "reviewer-bare", "no-role", "no-payload", "payload-str", "role-null", "case"],
)
def test_unsupported_role_wins_over_missing_fields(row: dict[str, Any]) -> None:
    v = classify_request_row(row)
    assert (v.action, v.request_id, v.reason) == ("reject", "r1", REJECT_UNSUPPORTED_ROLE)
    assert v.request is None


@pytest.mark.parametrize(
    "row",
    [
        _row(payload={"prompt": None}),
        _row(payload={"prompt": ""}),
        _row(payload={"prompt": 3}),
        {"id": "r1", "payload": {"role": "implementer"}},
        _row(project=None),
        _row(thread_id=""),
        _row(tag=1),
        _row(payload={"handoff_msg_id": None}),
        _row(payload={"branch": ""}),
        _row(payload={"branch_overridden": "yes"}),
    ],
    ids=[
        "prompt-null",
        "prompt-empty",
        "prompt-int",
        "only-role",
        "project-null",
        "thread-empty",
        "tag-int",
        "handoff-null",
        "branch-empty",
        "overridden-str",
    ],
)
def test_malformed_implementer_request_is_rejected(row: dict[str, Any]) -> None:
    v = classify_request_row(row)
    assert (v.action, v.request_id, v.reason) == ("reject", "r1", REJECT_MALFORMED)
    assert v.request is None


def test_well_formed_implementer_request_is_taken() -> None:
    v = classify_request_row(_row(payload={"branch": "loop/t-x"}))
    assert v.action == "take" and v.reason is None
    assert v.request is not None
    assert (v.request.request_id, v.request.role, v.request.project) == (
        "r1",
        "implementer",
        "spirrow-playproof",
    )
    assert v.request.branch == "loop/t-x"
    assert v.request.payload["prompt"] == "do the work"
