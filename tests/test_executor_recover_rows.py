"""Recovery step of ``mindwire executor-recover`` (ADR-2026-10-09-23 4c-3b; msg-13744)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.executor_pool.recover_rows import recover_completed
from spirrow_mindwire.executor_pool.recover_verdict import stop_verdict
from spirrow_mindwire.executor_pool.remote import RequestRow
from spirrow_mindwire.executor_pool.remote_dispatch_ledger import (
    RemoteDispatch,
    RemoteDispatchLedger,
)

DONE = RequestRow("req-1", "completed", state="done", completion_auth="token")


class _Client:
    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.asked: list[str] = []

    async def status(self, request_id: str) -> RequestRow | None:
        self.asked.append(request_id)
        if isinstance(self.answer, Exception):
            raise self.answer
        return self.answer  # type: ignore[no-any-return]


def _state(
    tmp_path: Path,
    *,
    inflight: object,
    request_id: str | None = "req-1",
    project: str | None = "p",
) -> Path:
    state = tmp_path / "s"
    state.mkdir()
    RemoteDispatchLedger(state).add(
        RemoteDispatch("run-1", "sg-proof-dev-01", "T-x", request_id, project)
    )
    text = inflight if isinstance(inflight, str) else json.dumps(inflight)
    (state / "conductor-inflight.json").write_text(text, encoding="utf-8")
    return state


def _row() -> dict[str, Any]:
    return {
        "run-1": {
            "project": "p",
            "key": "p/T-x",
            "executor": "sg-proof-dev-01",
            "transport": "remote",
        }
    }


def _run(state: Path, client: _Client) -> list[str]:
    return asyncio.run(recover_completed(state, client))  # type: ignore[arg-type]


def test_completed_with_token_clears_both_and_verdict_is_zero(tmp_path: Path) -> None:
    state = _state(tmp_path, inflight=_row())
    assert _run(state, _Client(DONE)) == ["run-1"]
    assert json.loads((state / "conductor-inflight.json").read_text(encoding="utf-8")) == {}
    assert RemoteDispatchLedger(state).load() == []
    assert stop_verdict(state).exit_code == 0


def test_interrupted_after_inflight_removal_is_recovered_next_time(tmp_path: Path) -> None:
    state = _state(tmp_path, inflight={})
    assert _run(state, _Client(DONE)) == ["run-1"]
    assert RemoteDispatchLedger(state).load() == []


@pytest.mark.parametrize(
    "answer",
    [
        None,
        RuntimeError("unreachable"),
        RequestRow("req-1", "claimed", state="claimed", completion_auth=None),
        RequestRow("req-1", "completed", state="done", completion_auth="operator"),
        RequestRow("req-1", "completed", state="done", completion_auth="TOKEN"),
    ],
)
def test_anything_but_completed_with_token_keeps_the_run(tmp_path: Path, answer: Any) -> None:
    state = _state(tmp_path, inflight=_row())
    assert _run(state, _Client(answer)) == []
    assert json.loads((state / "conductor-inflight.json").read_text(encoding="utf-8")) == _row()
    assert len(RemoteDispatchLedger(state).load()) == 1
    assert stop_verdict(state).exit_code == 10


def test_entry_without_request_id_is_not_asked_and_kept(tmp_path: Path) -> None:
    state = _state(tmp_path, inflight=_row(), request_id=None)
    client = _Client(DONE)
    assert _run(state, client) == []
    assert client.asked == []
    assert len(RemoteDispatchLedger(state).load()) == 1


@pytest.mark.parametrize("inflight", ["not json", {"run-1": {"executor": "other-host"}}])
def test_unreadable_or_mismatched_inflight_keeps_the_run(tmp_path: Path, inflight: object) -> None:
    state = _state(tmp_path, inflight=inflight)
    before = (state / "conductor-inflight.json").read_text(encoding="utf-8")
    assert _run(state, _Client(DONE)) == []
    assert (state / "conductor-inflight.json").read_text(encoding="utf-8") == before
    assert len(RemoteDispatchLedger(state).load()) == 1


def test_unreadable_ledger_recovers_nothing_and_writes_nothing(tmp_path: Path) -> None:
    state = tmp_path / "s"
    state.mkdir()
    (state / "remote-dispatch-ledger.json").write_text("{", encoding="utf-8")
    (state / "conductor-inflight.json").write_text(json.dumps(_row()), encoding="utf-8")
    client = _Client(DONE)
    assert _run(state, client) == []
    assert client.asked == []
    assert (state / "remote-dispatch-ledger.json").read_text(encoding="utf-8") == "{"


@pytest.mark.parametrize(
    "change",
    [{"key": "p/T-other"}, {"transport": "local"}, {"key": None}, {"transport": None}],
)
def test_row_of_another_turn_is_kept(tmp_path: Path, change: dict[str, Any]) -> None:
    # PR-gate round 1, obj 5: recovery deletes only the row this dispatch wrote.
    row = {**_row()["run-1"], **change}
    row = {k: v for k, v in row.items() if v is not None}
    state = _state(tmp_path, inflight={"run-1": row})
    before = (state / "conductor-inflight.json").read_text(encoding="utf-8")
    assert _run(state, _Client(DONE)) == []
    assert (state / "conductor-inflight.json").read_text(encoding="utf-8") == before
    assert len(RemoteDispatchLedger(state).load()) == 1


def test_replacement_during_status_is_kept(tmp_path: Path) -> None:
    """PR #761 gate round 2, obj 4: while recovery waits for req-1's status, run-1 is recovered
    elsewhere and re-dispatched as req-2. The stale req-1 completion must not delete req-2."""
    state = _state(tmp_path, inflight=_row())

    class Swap:
        async def status(self, request_id: str) -> RequestRow | None:
            ledger = RemoteDispatchLedger(state)
            ledger.remove("run-1")
            ledger.add(RemoteDispatch("run-1", "sg-proof-dev-01", "T-x", "req-2", "p"))
            return DONE

    assert asyncio.run(recover_completed(state, Swap())) == []  # type: ignore[arg-type]
    (entry,) = RemoteDispatchLedger(state).load()
    assert entry.request_id == "req-2"
    assert "run-1" in json.loads((state / "conductor-inflight.json").read_text(encoding="utf-8"))


def test_row_of_another_project_is_kept(tmp_path: Path) -> None:
    # PR #761 gate round 5, obj 2: same run id, executor, transport and thread, other project.
    row = {**_row()["run-1"], "project": "q", "key": "q/T-x"}
    state = _state(tmp_path, inflight={"run-1": row})
    before = (state / "conductor-inflight.json").read_text(encoding="utf-8")
    assert _run(state, _Client(DONE)) == []
    assert (state / "conductor-inflight.json").read_text(encoding="utf-8") == before
    assert len(RemoteDispatchLedger(state).load()) == 1
    assert stop_verdict(state).exit_code == 10


@pytest.mark.parametrize("inflight", [_row(), {}], ids=["row-present", "ledger-only"])
def test_entry_without_project_is_kept(tmp_path: Path, inflight: dict[str, Any]) -> None:
    # An entry recorded without a project cannot prove the row is its own: manual recovery,
    # also when its inflight row is already gone (PR #761 gate round 6, objection 1).
    state = _state(tmp_path, inflight=inflight, project=None)
    before = (state / "conductor-inflight.json").read_text(encoding="utf-8")
    assert _run(state, _Client(DONE)) == []
    assert (state / "conductor-inflight.json").read_text(encoding="utf-8") == before
    assert len(RemoteDispatchLedger(state).load()) == 1


@pytest.mark.parametrize("project", ["q", None], ids=["contradictory", "missing"])
def test_row_with_contradictory_project_is_kept(tmp_path: Path, project: str | None) -> None:
    # PR #761 gate round 6, obj 2: the key matches but the row's own project field does not.
    row = {**_row()["run-1"], "project": project}
    if project is None:
        del row["project"]
    state = _state(tmp_path, inflight={"run-1": row})
    before = (state / "conductor-inflight.json").read_text(encoding="utf-8")
    assert _run(state, _Client(DONE)) == []
    assert (state / "conductor-inflight.json").read_text(encoding="utf-8") == before
    assert len(RemoteDispatchLedger(state).load()) == 1
    assert stop_verdict(state).exit_code == 10
