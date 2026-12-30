from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from spirrow_mindwire.executor_pool import remote_dispatch_ledger as rdl
from spirrow_mindwire.executor_pool.remote_dispatch_ledger import (
    RemoteDispatch,
    RemoteDispatchLedger,
    RemoteLedgerUnreadableError,
)

D1 = RemoteDispatch(run_id="r1", executor="sg-proof-dev-01", thread_id="T-a", request_id="q1")
D2 = RemoteDispatch(run_id="r2", executor="sg-voxel-dev-01", thread_id="T-b")


def test_missing_file_is_empty(tmp_path: Path) -> None:
    assert RemoteDispatchLedger(tmp_path).load() == []


def test_add_and_remove_round_trip_and_file_is_kept(tmp_path: Path) -> None:
    led = RemoteDispatchLedger(tmp_path)
    led.add(D1)
    led.add(D2)
    assert RemoteDispatchLedger(tmp_path).load() == [D1, D2]
    led.remove("r1")
    led.remove("r2")
    assert led.load() == []
    assert led.path.exists()


def test_duplicate_run_id_is_refused(tmp_path: Path) -> None:
    led = RemoteDispatchLedger(tmp_path)
    led.add(D1)
    with pytest.raises(ValueError):
        led.add(D1)


@pytest.mark.parametrize(
    "body",
    [
        "not json",
        "[" * 5000 + "]" * 5000,
        json.dumps({"version": 2, "dispatches": []}),
        json.dumps({"version": True, "dispatches": []}),
        json.dumps({"version": 1.0, "dispatches": []}),
        json.dumps({"version": 1}),
        json.dumps({"version": 1, "dispatches": {}}),
        json.dumps({"version": 1, "dispatches": ["x"]}),
        json.dumps({"version": 1, "dispatches": [{"run_id": "r", "executor": "e"}]}),
        json.dumps(
            {"version": 1, "dispatches": [{"run_id": "r", "executor": "e", "thread_id": 1}]}
        ),
        json.dumps(
            {
                "version": 1,
                "dispatches": [{"run_id": "r", "executor": "e", "thread_id": "t", "request_id": 3}],
            }
        ),
        json.dumps(
            {
                "version": 1,
                "dispatches": [{"run_id": "r", "executor": "e", "thread_id": "t", "x": 1}],
            }
        ),
        json.dumps(
            {
                "version": 1,
                "dispatches": [
                    {"run_id": "r", "executor": "e", "thread_id": "t"},
                    {"run_id": "r", "executor": "e", "thread_id": "t"},
                ],
            }
        ),
    ],
)
def test_unreadable_ledger_raises(tmp_path: Path, body: str) -> None:
    led = RemoteDispatchLedger(tmp_path)
    led.path.write_text(body, encoding="utf-8")
    with pytest.raises(RemoteLedgerUnreadableError):
        led.load()
    # add() must refuse too, so no request can follow an unreadable ledger
    with pytest.raises(RemoteLedgerUnreadableError):
        led.add(D1)
    assert led.path.read_text(encoding="utf-8") == body


def test_failed_save_leaves_previous_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    led = RemoteDispatchLedger(tmp_path)
    led.add(D1)
    before = led.path.read_text(encoding="utf-8")

    def boom(src: object, dst: object) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", boom)
    with pytest.raises(OSError):
        led.add(D2)
    assert led.path.read_text(encoding="utf-8") == before
    assert led.load() == [D1]
    # PR #776 gate round 1, objection 4: the failed writer's temp file is not left behind
    assert sorted(p.name for p in tmp_path.iterdir() if ".tmp-" in p.name) == []


@pytest.mark.parametrize(
    "bad",
    [
        RemoteDispatch("r9", "", "T-a"),
        RemoteDispatch("", "e", "T-a"),
        RemoteDispatch("r9", "e", ""),
        RemoteDispatch("r9", "e", "T-a", project=""),
    ],
)
def test_invalid_entry_is_refused_and_ledger_kept(tmp_path: Path, bad: RemoteDispatch) -> None:
    """PR #776 gate round 1, objection 1: an add that succeeds never makes the next load fail."""
    led = RemoteDispatchLedger(tmp_path)
    led.add(D1)
    before = led.path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        led.add(bad)
    assert led.path.read_text(encoding="utf-8") == before
    assert led.load() == [D1]


def test_stop_reason_spelling() -> None:
    assert rdl.STOP_REASON_UNREADABLE == "remote-ledger-unreadable"


@pytest.mark.parametrize(
    "text",
    [
        '{"version": 1, "dispatches": [{"run_id": "r1", "executor": "e", "thread_id": "T"}],'
        ' "dispatches": []}',
        '{"version": 1, "dispatches": [{"run_id": "r1", "run_id": "r2", "executor": "e",'
        ' "thread_id": "T"}]}',
        '{"version": 1, "dispatches": [{"run_id": "r1", "executor": "e", "thread_id": "T",'
        ' "thread_id": "U"}]}',
    ],
)
def test_duplicate_members_are_unreadable(tmp_path: Path, text: str) -> None:
    # PR #761 gate round 5, obj 3: a duplicate member must not silently hide a dispatch.
    (tmp_path / rdl.LEDGER_FILENAME).write_text(text, encoding="utf-8")
    with pytest.raises(RemoteLedgerUnreadableError):
        RemoteDispatchLedger(tmp_path).load()


@pytest.mark.parametrize(
    "bad",
    [
        RemoteDispatch("\ud83d\ude00", "e", "T-b"),
        RemoteDispatch("\ud83d", "e", "T-b"),
        RemoteDispatch("r9", "e\udc00", "T-b"),
        RemoteDispatch("r9", "e", "T-b", request_id="\ud800"),
        RemoteDispatch("r9", "e", "T-b", project="p\udfff"),
    ],
)
def test_surrogate_field_is_refused(tmp_path: Path, bad: RemoteDispatch) -> None:
    """PR #776 gate round 2, objection 1: "\U0001f600" and its surrogate pair are written the
    same in JSON, so a surrogate is refused and the ledger stays readable and unchanged."""
    led = RemoteDispatchLedger(tmp_path)
    led.add(RemoteDispatch("\U0001f600", "e", "T-a"))
    before = led.path.read_text(encoding="utf-8")
    with pytest.raises(ValueError):
        led.add(bad)
    assert led.path.read_text(encoding="utf-8") == before
    assert [d.run_id for d in led.load()] == ["\U0001f600"]
