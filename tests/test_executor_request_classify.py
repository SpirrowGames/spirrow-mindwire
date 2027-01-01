"""classify_request_row (ADR-2026-10-09-23 unit 4c-3c, Bohr msg-15107 Obj-3-2)."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from spirrow_mindwire.executor_pool.event_codec import encode_event
from spirrow_mindwire.executor_pool.request_classify import (
    REJECT_BINDING_MISMATCH,
    REJECT_IDENTITY_MISMATCH,
    REJECT_MALFORMED,
    REJECT_PROJECT_NOT_SERVED,
    REJECT_UNSUPPORTED_ROLE,
    classify_request_row,
    verify_request_binding,
)
from spirrow_mindwire.value_objects import ChatroomEvent, EventType, NewMessagePayload, ThreadRef


def _event(project: str = "spirrow-playproof", thread: str = "T-x") -> ChatroomEvent:
    return ChatroomEvent(
        event_id="01JEV",
        event_type=EventType.NEW_MESSAGE,
        thread_ref=ThreadRef(project, thread, f"chatroom://{project}/{thread}"),
        occurred_at=datetime(2027, 1, 1, tzinfo=UTC),
        payload=NewMessagePayload("msg-1", "Bohr", "do the work", None),
    )


def _row(**over: Any) -> dict[str, Any]:
    payload = {
        "role": "implementer",
        "handoff_msg_id": "msg-1",
        "identity": "Heisenberg",
        "event": encode_event(_event()),
    }
    payload.update(over.pop("payload", {}))
    row: dict[str, Any] = {
        "id": "r1",
        "executor": "sg-proof-dev-01",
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
        _row(payload={"event": None}),
        _row(payload={"event": {}}),
        _row(payload={"event": "do the work"}),
        {"id": "r1", "payload": {"role": "implementer"}},
        _row(project=None),
        _row(thread_id=""),
        _row(tag=1),
        _row(payload={"handoff_msg_id": None}),
        _row(payload={"branch": ""}),
        _row(payload={"branch_overridden": "yes"}),
    ],
    ids=[
        "event-null",
        "event-empty",
        "event-str",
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
    assert v.event == _event()


_SELF: dict[str, Any] = {
    "executor": "sg-proof-dev-01",
    "identity": "Heisenberg",
    "projects": ("spirrow-playproof",),
}


def _without(row: dict[str, Any], key: str, *, in_payload: bool = False) -> dict[str, Any]:
    if in_payload:
        row["payload"].pop(key)
    else:
        row.pop(key)
    return row


def _bind(row: dict[str, Any], **cfg: Any) -> str | None:
    v = classify_request_row(row)
    assert v.action == "take" and v.request is not None and v.event is not None
    return verify_request_binding(row, v.request, v.event, **{**_SELF, **cfg})


def test_matching_binding_passes() -> None:
    assert _bind(_row()) is None


@pytest.mark.parametrize(
    ("row", "cfg", "reason"),
    [
        (_row(executor="sg-voxel-dev-01"), {}, REJECT_BINDING_MISMATCH),
        (_row(executor=None), {}, REJECT_BINDING_MISMATCH),
        (_without(_row(), "executor"), {}, REJECT_BINDING_MISMATCH),
        (_row(payload={"event": encode_event(_event(thread="T-y"))}), {}, REJECT_BINDING_MISMATCH),
        (
            _row(payload={"event": encode_event(_event(project="spirrow-voxelworld"))}),
            {},
            REJECT_BINDING_MISMATCH,
        ),
        (_row(payload={"identity": "Bohr"}), {}, REJECT_IDENTITY_MISMATCH),
        (_row(payload={"identity": None}), {}, REJECT_IDENTITY_MISMATCH),
        (_without(_row(), "identity", in_payload=True), {}, REJECT_IDENTITY_MISMATCH),
        (_row(), {"projects": ("spirrow-voxelworld",)}, REJECT_PROJECT_NOT_SERVED),
        (_row(), {"projects": ()}, REJECT_PROJECT_NOT_SERVED),
        # first failing check decides: wrong executor beats wrong identity and project
        (
            _row(executor="x", payload={"identity": "Bohr"}),
            {"projects": ()},
            REJECT_BINDING_MISMATCH,
        ),
        (_row(payload={"identity": "Bohr"}), {"projects": ()}, REJECT_IDENTITY_MISMATCH),
    ],
    ids=[
        "executor-other",
        "executor-null",
        "executor-missing",
        "event-thread",
        "event-project",
        "identity-other",
        "identity-null",
        "identity-missing",
        "project-other",
        "project-none",
        "order-executor-first",
        "order-identity-before-project",
    ],
)
def test_binding_mismatch_is_refused(row: dict[str, Any], cfg: dict[str, Any], reason: str) -> None:
    assert _bind(row, **cfg) == reason


@pytest.mark.parametrize("projects", ["spirrow-playproof", b"spirrow-playproof"])
def test_string_project_list_is_refused(projects: Any) -> None:
    # "playproof" is a substring of the configured name; a bare string must not pass as a list
    row = _row(project="playproof", payload={"event": encode_event(_event(project="playproof"))})
    with pytest.raises(TypeError):
        _bind(row, projects=projects)
