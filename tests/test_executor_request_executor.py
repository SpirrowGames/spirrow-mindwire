"""UsedRequestStore and RequestTurnExecutor (ADR-2026-10-09-23 unit 4c-3d-2, Bohr msg-15881)."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.executor_pool.event_codec import encode_event
from spirrow_mindwire.executor_pool.executor_port import TurnRequest, TurnResult
from spirrow_mindwire.executor_pool.request_classify import (
    REJECT_BINDING_MISMATCH,
    REJECT_IDENTITY_MISMATCH,
    REJECT_PROJECT_NOT_SERVED,
    RowVerdict,
    classify_request_row,
)
from spirrow_mindwire.executor_pool.request_executor import (
    REFUSE_ALREADY_USED,
    REFUSE_STORE_UNAVAILABLE,
    RequestTurnExecutor,
    UsedRequestStore,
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


def _row(request_id: str = "r1", **over: Any) -> dict[str, Any]:
    payload = {
        "role": "implementer",
        "handoff_msg_id": "msg-1",
        "identity": "Heisenberg",
        "event": encode_event(_event()),
    }
    payload.update(over.pop("payload", {}))
    row: dict[str, Any] = {
        "id": request_id,
        "executor": "sg-proof-dev-01",
        "project": "spirrow-playproof",
        "thread_id": "T-x",
        "tag": "executor/v1",
        "payload": payload,
    }
    row.update(over)
    return row


class _Runner:
    def __init__(self, raises: bool = False) -> None:
        self.calls: list[str] = []
        self.raises = raises

    def __call__(self, request: TurnRequest, event: ChatroomEvent) -> TurnResult:
        self.calls.append(request.request_id)
        if self.raises:
            raise RuntimeError("turn crashed")
        return TurnResult(request_id=request.request_id, ok=True, body="done")


def _executor(store: UsedRequestStore, runner: _Runner) -> RequestTurnExecutor:
    return RequestTurnExecutor(
        executor="sg-proof-dev-01",
        identity="Heisenberg",
        projects=("spirrow-playproof",),
        store=store,
        run_turn=runner,
    )


def _take(row: dict[str, Any]) -> RowVerdict:
    verdict = classify_request_row(row)
    assert verdict.action == "take"
    return verdict


# --- UsedRequestStore ---------------------------------------------------------------------


def test_recorded_id_is_refused_again(tmp_path: Path) -> None:
    store = UsedRequestStore(tmp_path / "used.txt")
    assert store.check_and_record("r1") is None
    assert store.check_and_record("r1") == REFUSE_ALREADY_USED
    assert store.check_and_record("r2") is None
    assert (tmp_path / "used.txt").read_text(encoding="utf-8") == "r1\nr2\n"


def test_record_survives_restart(tmp_path: Path) -> None:
    path = tmp_path / "used.txt"
    assert UsedRequestStore(path).check_and_record("r1") is None
    # a new instance is what a restarted executor builds; only the file carries the record
    assert UsedRequestStore(path).check_and_record("r1") == REFUSE_ALREADY_USED


def _dir_in_place(tmp_path: Path) -> Path:
    path = tmp_path / "used.txt"
    path.mkdir()
    return path


def _missing_parent(tmp_path: Path) -> Path:
    return tmp_path / "no-such-dir" / "used.txt"


def _garbage_line(tmp_path: Path) -> Path:
    path = tmp_path / "used.txt"
    path.write_text("r1\nnot a/request id\n", encoding="utf-8")
    return path


def _undecodable(tmp_path: Path) -> Path:
    path = tmp_path / "used.txt"
    path.write_bytes(b"r1\n\xff\xfe\n")
    return path


@pytest.mark.parametrize(
    "make",
    [_dir_in_place, _missing_parent, _garbage_line, _undecodable],
    ids=["path-is-dir", "missing-parent", "garbage-line", "undecodable"],
)
def test_unavailable_store_refuses(tmp_path: Path, make: Any) -> None:
    path = make(tmp_path)
    assert UsedRequestStore(path).check_and_record("r9") == REFUSE_STORE_UNAVAILABLE
    assert not (tmp_path / "no-such-dir").exists()


def test_write_failure_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(fd: int) -> None:
        raise OSError("disk gone")

    monkeypatch.setattr("spirrow_mindwire.executor_pool.request_executor.os.fsync", _boom)
    assert UsedRequestStore(tmp_path / "used.txt").check_and_record("r1") == (
        REFUSE_STORE_UNAVAILABLE
    )


def test_non_request_id_is_a_caller_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        UsedRequestStore(tmp_path / "used.txt").check_and_record("a\nb")


# --- RequestTurnExecutor ------------------------------------------------------------------


def test_fresh_bound_request_runs_once(tmp_path: Path) -> None:
    runner = _Runner()
    row = _row()
    outcome = _executor(UsedRequestStore(tmp_path / "used.txt"), runner).execute(row, _take(row))
    assert outcome.status == "ran"
    assert outcome.result is not None and outcome.result.body == "done"
    assert runner.calls == ["r1"]


@pytest.mark.parametrize(
    ("row", "code"),
    [
        (_row(executor="sg-voxel-dev-01"), REJECT_BINDING_MISMATCH),
        (_row(payload={"event": encode_event(_event(thread="T-y"))}), REJECT_BINDING_MISMATCH),
        (_row(payload={"identity": "Bohr"}), REJECT_IDENTITY_MISMATCH),
        (
            _row(
                project="spirrow-voxelworld",
                payload={"event": encode_event(_event(project="spirrow-voxelworld"))},
            ),
            REJECT_PROJECT_NOT_SERVED,
        ),
    ],
    ids=["executor", "thread-ref", "identity", "project"],
)
def test_binding_refusal_runs_nothing(tmp_path: Path, row: dict[str, Any], code: str) -> None:
    runner = _Runner()
    path = tmp_path / "used.txt"
    outcome = _executor(UsedRequestStore(path), runner).execute(row, _take(row))
    assert (outcome.status, outcome.reason) == ("refused", code)
    assert runner.calls == []
    # a misrouted request is not consumed: the store holds nothing for it
    assert not path.exists() or path.read_text(encoding="utf-8") == ""


def test_store_refusal_runs_nothing(tmp_path: Path) -> None:
    """Einstein's go advisory: duplicate id and unavailable store both keep the runner idle."""
    runner = _Runner()
    store = UsedRequestStore(tmp_path / "used.txt")
    assert store.check_and_record("r1") is None
    row = _row()
    dup = _executor(store, runner).execute(row, _take(row))
    assert (dup.status, dup.reason) == ("refused", REFUSE_ALREADY_USED)

    broken = UsedRequestStore(_missing_parent(tmp_path))
    row2 = _row("r2")
    down = _executor(broken, runner).execute(row2, _take(row2))
    assert (down.status, down.reason) == ("refused", REFUSE_STORE_UNAVAILABLE)
    assert runner.calls == []


def test_crashed_turn_is_not_rerun(tmp_path: Path) -> None:
    store = UsedRequestStore(tmp_path / "used.txt")
    row = _row()
    crashing = _Runner(raises=True)
    with pytest.raises(RuntimeError):
        _executor(store, crashing).execute(row, _take(row))
    again = _Runner()
    outcome = _executor(store, again).execute(row, _take(row))
    assert (outcome.status, outcome.reason) == ("refused", REFUSE_ALREADY_USED)
    assert crashing.calls == ["r1"] and again.calls == []


@pytest.mark.parametrize(
    "verdict",
    [RowVerdict("ignore"), RowVerdict("reject", request_id="r1", reason="unsupported-role")],
    ids=["ignore", "reject"],
)
def test_non_take_verdict_is_a_caller_error(tmp_path: Path, verdict: RowVerdict) -> None:
    runner = _Runner()
    with pytest.raises(ValueError):
        _executor(UsedRequestStore(tmp_path / "used.txt"), runner).execute(_row(), verdict)
    assert runner.calls == []
