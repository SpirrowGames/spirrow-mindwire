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
from spirrow_mindwire.executor_pool.remote import (
    InflightStore,
    RemoteTurnDriver,
    RequestRow,
    TurnRequestUnreachableError,
)
from spirrow_mindwire.executor_pool.remote_dispatch_ledger import (
    RemoteDispatch,
    RemoteDispatchLedger,
)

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
        self.mint = _ids()

    async def create(self, *, request_id: str, **_: Any) -> Any:
        ledger = RemoteDispatchLedger(self.state_dir).load()
        inflight = json.loads((self.state_dir / CONDUCTOR_INFLIGHT_FILENAME).read_text())
        self.seen_on_create.append(
            (any(d.request_id == request_id for d in ledger), request_id in inflight)
        )
        self.created.append(request_id)
        return None


def _ids() -> Any:
    # Distinct successive ids, as the production generator mints (PR #761 gate round 3, obj 1).
    n = 0

    def mint() -> str:
        nonlocal n
        n += 1
        return f"r{n}"

    return mint


def _driver(state_dir: Path, req: Requests) -> RemoteTurnDriver:
    return RemoteTurnDriver(
        store=InflightStore(state_dir),
        requests=req,  # type: ignore[arg-type]
        poster=None,  # type: ignore[arg-type]
        executor_live=lambda _n: True,
        new_id=req.mint,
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

    monkeypatch.setattr(remote_dispatch, "_write_inflight", crash)
    with pytest.raises(CrashError):
        _start(tmp_path, req)
    monkeypatch.undo()
    assert req.created == []
    verdict = stop_verdict(tmp_path)
    assert verdict.exit_code == 10
    assert verdict.line == STOP_LINE
    # A retry of the same handoff mints a new id (r2) and is still refused before any request is
    # created: the thread has an outstanding ledger entry.
    with pytest.raises(ValueError, match="outstanding dispatch 'r1'"):
        _start(tmp_path, req)
    assert req.created == []
    assert [d.run_id for d in RemoteDispatchLedger(tmp_path).load()] == [RUN]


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
    # The retry mints r2; both records of r1 are on disk, and r2 is refused before any request.
    with pytest.raises(ValueError, match="outstanding dispatch 'r1'"):
        _start(tmp_path, req)
    assert req.created == []
    assert set(json.loads((tmp_path / CONDUCTOR_INFLIGHT_FILENAME).read_text())) == {RUN}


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


def test_remote_row_for_the_thread_refuses_a_new_dispatch(tmp_path: Path) -> None:
    # PR #761 gate round 3, obj 1: an inflight remote row for the thread's key (its ledger entry
    # already gone) still refuses a new run id.
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text(
        json.dumps(
            {
                "old": {
                    "project": "spirrow-playproof",
                    "key": "spirrow-playproof/T-canary",
                    "executor": EXECUTOR,
                    "transport": "remote",
                }
            }
        ),
        encoding="utf-8",
    )
    inflight = tmp_path / CONDUCTOR_INFLIGHT_FILENAME
    before = inflight.read_text(encoding="utf-8")
    req = Requests(tmp_path)
    with pytest.raises(ValueError, match="already has a remote row 'old'"):
        _start(tmp_path, req)
    assert req.created == []
    # Round 4, obj 2: the refusal writes nothing — no ledger entry for the refused id, the inflight
    # file byte-for-byte unchanged — so clearing the original row lets the next dispatch through.
    assert RemoteDispatchLedger(tmp_path).load() == []
    assert inflight.read_text(encoding="utf-8") == before
    _empty_inflight(tmp_path)
    _start(tmp_path, req)
    assert req.created == ["r2"]
    assert [d.run_id for d in RemoteDispatchLedger(tmp_path).load()] == ["r2"]


@pytest.mark.parametrize(
    "text",
    [
        None,
        "[]",
        '{"run-0": 1}',
        json.dumps({"*": {"project": "*", "reason": "absent"}}),
        json.dumps({"r1": {"project": "q", "key": "q/T-other", "transport": "local"}}),
    ],
)
def test_inflight_refusal_writes_no_ledger_entry(tmp_path: Path, text: str | None) -> None:
    # PR #761 gate round 5, obj 1: every inflight refusal (missing file, wrong shape, '*' marker,
    # a taken run id) is decided before the ledger write, so the ledger stays empty and a retry
    # after the inflight file is repaired goes through.
    inflight = tmp_path / CONDUCTOR_INFLIGHT_FILENAME
    if text is not None:
        inflight.write_text(text, encoding="utf-8")
    req = Requests(tmp_path)
    with pytest.raises(ValueError):
        _start(tmp_path, req)
    assert req.created == []
    assert not (tmp_path / "remote-dispatch-ledger.json").exists()
    assert RemoteDispatchLedger(tmp_path).load() == []
    if text is None:
        assert not inflight.exists()
    else:
        assert inflight.read_text(encoding="utf-8") == text
    _empty_inflight(tmp_path)
    _start(tmp_path, req)
    assert req.created == ["r2"]
    (entry,) = RemoteDispatchLedger(tmp_path).load()
    assert (entry.run_id, entry.project) == ("r2", "spirrow-playproof")


# --- PR #761 gate round 6, objections 3 and 4 ------------------------------------------------


class _Withdrawing(Requests):
    """The create goes unanswered; the next step's withdraw is definitive."""

    async def create(self, *, request_id: str, **kw: Any) -> Any:
        await super().create(request_id=request_id, **kw)
        raise TurnRequestUnreachableError("no answer")

    async def withdraw(self, *, request_id: str, **_: Any) -> Any:
        return "withdrawn", RequestRow(request_id, "withdrawn")


def _inflight(state_dir: Path) -> dict[str, Any]:
    return json.loads((state_dir / CONDUCTOR_INFLIGHT_FILENAME).read_text())  # type: ignore[no-any-return]


def test_withdrawal_clears_records_and_allows_a_fresh_start(tmp_path: Path) -> None:
    _empty_inflight(tmp_path)
    req = _Withdrawing(tmp_path)
    driver = _driver(tmp_path, req)
    asyncio.run(driver.start(**START_KW))
    assert stop_verdict(tmp_path).exit_code == 10  # recorded while the create is unknown
    asyncio.run(driver.step())  # definitive withdrawal
    assert RemoteDispatchLedger(tmp_path).load() == []
    assert _inflight(tmp_path) == {}
    assert stop_verdict(tmp_path).exit_code == 0
    asyncio.run(driver.start(**START_KW))  # the thread is no longer held
    assert req.created == ["r1", "r2"]


class _Polled(Requests):
    def __init__(self, state_dir: Path, status: str) -> None:
        super().__init__(state_dir)
        self.answer = status

    async def status(self, request_id: str) -> RequestRow | None:
        return RequestRow(request_id, self.answer)


@pytest.mark.parametrize("status", ["rejected", "withdrawn"])
def test_rejection_and_foreign_withdrawal_clear_records(tmp_path: Path, status: str) -> None:
    _empty_inflight(tmp_path)
    req = _Polled(tmp_path, status)
    driver = _driver(tmp_path, req)
    asyncio.run(driver.start(**START_KW))
    asyncio.run(driver.step())  # sent -> never ran
    assert RemoteDispatchLedger(tmp_path).load() == []
    assert _inflight(tmp_path) == {}
    assert stop_verdict(tmp_path).exit_code == 0


ROW = {
    "project": "spirrow-playproof",
    "key": "spirrow-playproof/T-canary",
    "executor": EXECUTOR,
    "transport": "remote",
}


@pytest.mark.parametrize(
    ("entry", "row"),
    [
        # same run id and thread key, another request id: a replacement dispatch
        (RemoteDispatch(RUN, EXECUTOR, "T-canary", "other-req", "spirrow-playproof"), ROW),
        # same run/request id, another project
        (RemoteDispatch(RUN, EXECUTOR, "T-canary", RUN, "q"), ROW),
        # same run/request id, another executor
        (RemoteDispatch(RUN, "sg-voxel-dev-01", "T-canary", RUN, "spirrow-playproof"), ROW),
        # our ledger entry, but the inflight row's ownership fields contradict it
        (
            RemoteDispatch(RUN, EXECUTOR, "T-canary", RUN, "spirrow-playproof"),
            {**ROW, "project": "q"},
        ),
        (
            RemoteDispatch(RUN, EXECUTOR, "T-canary", RUN, "spirrow-playproof"),
            {**ROW, "executor": "sg-voxel-dev-01"},
        ),
    ],
    ids=["other-request", "other-project", "other-executor", "row-project", "row-executor"],
)
def test_forget_keeps_a_replacement_dispatch(
    tmp_path: Path, entry: RemoteDispatch, row: dict[str, Any]
) -> None:
    RemoteDispatchLedger(tmp_path).add(entry)
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text(json.dumps({RUN: row}), encoding="utf-8")
    before = (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).read_text(encoding="utf-8")
    remote_dispatch.forget_dispatch(
        tmp_path, run_id=RUN, project="spirrow-playproof", thread_id="T-canary", executor=EXECUTOR
    )
    assert (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).read_text(encoding="utf-8") == before
    assert RemoteDispatchLedger(tmp_path).load() == [entry]
