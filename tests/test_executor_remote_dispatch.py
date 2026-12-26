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
from spirrow_mindwire.executor_pool.remote_dispatch import record_dispatch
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
            (any(d.request_id == request_id for d in ledger), "run-1" in inflight)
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


def _hook(state_dir: Path) -> Any:
    return record_dispatch(
        state_dir,
        run_id="run-1",
        project="spirrow-playproof",
        thread_id="T-canary",
        executor=EXECUTOR,
    )


def _start(state_dir: Path, req: Requests, hook: Any) -> Any:
    return asyncio.run(_driver(state_dir, req).start(**START_KW, before_create=hook))


def _empty_inflight(state_dir: Path) -> None:
    (state_dir / CONDUCTOR_INFLIGHT_FILENAME).write_text("{}", encoding="utf-8")


def test_ledger_and_inflight_are_on_disk_before_create(tmp_path: Path) -> None:
    _empty_inflight(tmp_path)
    req = Requests(tmp_path)
    _start(tmp_path, req, _hook(tmp_path))
    assert req.created == ["r1"]
    assert req.seen_on_create == [(True, True)]
    row = json.loads((tmp_path / CONDUCTOR_INFLIGHT_FILENAME).read_text())["run-1"]
    assert row["executor"] == EXECUTOR and row["transport"] == "remote"


def test_hook_failure_sends_no_request(tmp_path: Path) -> None:
    req = Requests(tmp_path)

    def boom(_rid: str) -> None:
        raise CrashError

    with pytest.raises(CrashError):
        _start(tmp_path, req, boom)
    assert req.created == []
    assert InflightStore(tmp_path).load() is None


def test_interrupt_after_ledger_sends_nothing_twice(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _empty_inflight(tmp_path)
    req = Requests(tmp_path)

    def crash(*_a: Any, **_k: Any) -> None:
        raise CrashError

    monkeypatch.setattr(remote_dispatch, "_add_inflight_row", crash)
    with pytest.raises(CrashError):
        _start(tmp_path, req, _hook(tmp_path))
    monkeypatch.undo()
    assert req.created == []
    verdict = stop_verdict(tmp_path)
    assert verdict.exit_code == 10
    assert verdict.line == f"stop-reason=inflight-row executor={EXECUTOR} run_id=run-1"
    # A retried dispatch of the same run is refused before any request is created.
    with pytest.raises(ValueError):
        _start(tmp_path, req, _hook(tmp_path))
    assert req.created == []


def test_interrupt_after_inflight_sends_nothing_twice(tmp_path: Path) -> None:
    _empty_inflight(tmp_path)
    req = Requests(tmp_path)
    inner = _hook(tmp_path)

    def hook_then_crash(rid: str) -> None:
        inner(rid)
        raise CrashError

    with pytest.raises(CrashError):
        _start(tmp_path, req, hook_then_crash)
    assert req.created == []
    verdict = stop_verdict(tmp_path)
    assert verdict.exit_code == 10
    assert verdict.line == f"stop-reason=inflight-row executor={EXECUTOR} run_id=run-1"
    with pytest.raises(ValueError):
        _start(tmp_path, req, _hook(tmp_path))
    assert req.created == []


def test_marker_present_refuses_dispatch(tmp_path: Path) -> None:
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text(
        json.dumps({"*": {"project": "*", "reason": "absent"}}), encoding="utf-8"
    )
    req = Requests(tmp_path)
    with pytest.raises(ValueError):
        _start(tmp_path, req, _hook(tmp_path))
    assert req.created == []


def test_missing_inflight_file_sends_no_request(tmp_path: Path) -> None:
    # PR-gate round 1, obj 6: a missing inflight file is the verdict's stop, never an empty store.
    req = Requests(tmp_path)
    with pytest.raises(ValueError, match="missing"):
        _start(tmp_path, req, _hook(tmp_path))
    assert req.created == []
    assert not (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).exists()


@pytest.mark.parametrize("text", ["[]", '{"run-0": 1}'])
def test_malformed_inflight_file_sends_no_request(tmp_path: Path, text: str) -> None:
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text(text, encoding="utf-8")
    req = Requests(tmp_path)
    with pytest.raises(ValueError):
        _start(tmp_path, req, _hook(tmp_path))
    assert req.created == []
    assert (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).read_text(encoding="utf-8") == text


def test_start_requires_the_recording_hook(tmp_path: Path) -> None:
    # PR-gate round 1, obj 1: no caller can create a request without recording it.
    kw = {k: v for k, v in START_KW.items() if k != "before_create"}
    with pytest.raises(TypeError):
        asyncio.run(_driver(tmp_path, Requests(tmp_path)).start(**kw))
