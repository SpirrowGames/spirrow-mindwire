"""Dispatch order ledger -> inflight -> request (ADR-2026-10-09-23 unit 4c-3b, msg-13744 item 2)."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.executor_pool import remote_dispatch
from spirrow_mindwire.executor_pool.recover_verdict import (
    CONDUCTOR_INFLIGHT_FILENAME,
    stop_verdict,
)
from spirrow_mindwire.executor_pool.remote import InflightStore, RemoteTurnDriver
from spirrow_mindwire.executor_pool.remote_dispatch_ledger import RemoteDispatchLedger

EXECUTOR = "sg-proof-dev-01"
START_KW: dict[str, Any] = {
    "project": "spirrow-playproof",
    "thread_id": "T-canary",
    "executor": EXECUTOR,
    "tag": "executor/v1",
    "handoff_msg_id": "msg-100",
    "author": "implementer-1",
    "role": "implementer",
    "payload": {"k": "v"},
}


class CrashError(Exception):
    pass


class Requests:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.created: list[str] = []
        self.seen_on_create: list[tuple[bool, bool]] = []

    async def create(self, *, request_id: str, **_: Any) -> Any:
        ledger = RemoteDispatchLedger(self.state_dir).load()
        inflight = json.loads((self.state_dir / CONDUCTOR_INFLIGHT_FILENAME).read_text())
        self.seen_on_create.append(
            (any(d.request_id == request_id for d in ledger), request_id in inflight)
        )
        self.created.append(request_id)
        return None


def _driver(state_dir: Path, req: Requests) -> RemoteTurnDriver:
    return RemoteTurnDriver(
        store=InflightStore(state_dir),
        requests=req,  # type: ignore[arg-type]
        poster=None,  # type: ignore[arg-type]
        executor_live=lambda _n: True,
        new_id=lambda: "r1",
    )


def _start(state_dir: Path, req: Requests) -> Any:
    return asyncio.run(_driver(state_dir, req).start(**START_KW))


def _empty_inflight(state_dir: Path) -> None:
    (state_dir / CONDUCTOR_INFLIGHT_FILENAME).write_text("{}", encoding="utf-8")


RUN = "r1"  # the driver keys the records by the minted request id (gate round 2, objection 1)
STOP_LINE = f"stop-reason=inflight-row executor={EXECUTOR} run_id={RUN}"


def test_every_start_records_before_create(tmp_path: Path) -> None:
    _empty_inflight(tmp_path)
    req = Requests(tmp_path)
    _start(tmp_path, req)
    assert req.created == [RUN]
    assert req.seen_on_create == [(True, True)]
    row = json.loads((tmp_path / CONDUCTOR_INFLIGHT_FILENAME).read_text())[RUN]
    assert row["executor"] == EXECUTOR and row["transport"] == "remote"
    assert row["key"] == "spirrow-playproof/T-canary"
    (entry,) = RemoteDispatchLedger(tmp_path).load()
    assert (entry.run_id, entry.request_id, entry.thread_id) == (RUN, RUN, "T-canary")


def test_record_failure_sends_no_request(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _empty_inflight(tmp_path)
    req = Requests(tmp_path)

    def boom(*_a: Any, **_k: Any) -> None:
        raise CrashError

    monkeypatch.setattr(RemoteDispatchLedger, "add_locked", boom)
    with pytest.raises(CrashError):
        _start(tmp_path, req)
    assert req.created == []
    assert InflightStore(tmp_path).load() is None
    assert json.loads((tmp_path / CONDUCTOR_INFLIGHT_FILENAME).read_text()) == {}


def test_interrupt_after_ledger_sends_nothing_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _empty_inflight(tmp_path)
    req = Requests(tmp_path)

    def crash(*_a: Any, **_k: Any) -> None:
        raise CrashError

    monkeypatch.setattr(remote_dispatch, "_add_inflight_row", crash)
    with pytest.raises(CrashError):
        _start(tmp_path, req)
    monkeypatch.undo()
    assert req.created == []
    verdict = stop_verdict(tmp_path)
    assert verdict.exit_code == 10
    assert verdict.line == STOP_LINE
    # A retried dispatch of the same run is refused before any request is created.
    with pytest.raises(ValueError):
        _start(tmp_path, req)
    assert req.created == []


def test_interrupt_after_inflight_sends_nothing_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _empty_inflight(tmp_path)
    req = Requests(tmp_path)

    def crash(*_a: Any, **_k: Any) -> None:
        raise CrashError

    monkeypatch.setattr(InflightStore, "save", crash)
    with pytest.raises(CrashError):
        _start(tmp_path, req)
    monkeypatch.undo()
    assert req.created == []
    verdict = stop_verdict(tmp_path)
    assert verdict.exit_code == 10
    assert verdict.line == STOP_LINE
    with pytest.raises(ValueError):
        _start(tmp_path, req)
    assert req.created == []


def test_marker_present_refuses_dispatch(tmp_path: Path) -> None:
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text(
        json.dumps({"*": {"project": "*", "reason": "absent"}}), encoding="utf-8"
    )
    req = Requests(tmp_path)
    with pytest.raises(ValueError):
        _start(tmp_path, req)
    assert req.created == []


def test_missing_inflight_file_sends_no_request(tmp_path: Path) -> None:
    # PR-gate round 1, obj 6: a missing inflight file is the verdict's stop, never an empty store.
    req = Requests(tmp_path)
    with pytest.raises(ValueError, match="missing"):
        _start(tmp_path, req)
    assert req.created == []
    assert not (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).exists()


@pytest.mark.parametrize("text", ["[]", '{"run-0": 1}'])
def test_malformed_inflight_file_sends_no_request(tmp_path: Path, text: str) -> None:
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text(text, encoding="utf-8")
    req = Requests(tmp_path)
    with pytest.raises(ValueError):
        _start(tmp_path, req)
    assert req.created == []
    assert (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).read_text(encoding="utf-8") == text
