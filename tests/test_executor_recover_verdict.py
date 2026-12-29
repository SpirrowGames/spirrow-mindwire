"""The stop decision of ``mindwire executor-recover`` (4c-3b unit 3; thread msg-12681 §3a)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spirrow_mindwire.executor_pool.recover_verdict import (
    CONDUCTOR_INFLIGHT_FILENAME,
    EXIT_IN_FLIGHT,
    STOP_REASONS,
    stop_verdict,
)
from spirrow_mindwire.executor_pool.remote_dispatch_ledger import (
    LEDGER_FILENAME,
    RemoteDispatch,
    RemoteDispatchLedger,
)

GUID = "0f3c2a9e4b5d4c6e8f7a1b2c3d4e5f60"


def _inflight(state: Path, rows: object) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / CONDUCTOR_INFLIGHT_FILENAME).write_text(json.dumps(rows), encoding="utf-8")


def test_reasons_are_exactly_the_four_the_sweep_reads() -> None:
    assert STOP_REASONS == (
        "inflight-row",
        "marker-absent",
        "marker-corrupt",
        "remote-ledger-unreadable",
    )


def test_nothing_left_is_exit_0(tmp_path: Path) -> None:
    _inflight(tmp_path, {})
    v = stop_verdict(tmp_path)
    assert (v.exit_code, v.line) == (0, None)


def test_missing_inflight_file_is_marker_absent(tmp_path: Path) -> None:
    v = stop_verdict(tmp_path)
    assert (v.exit_code, v.line) == (EXIT_IN_FLIGHT, "stop-reason=marker-absent")


@pytest.mark.parametrize(
    ("rows", "line"),
    [
        ({"*": {"project": "*", "reason": "absent", "at": "t"}}, "stop-reason=marker-absent"),
        ({"*": {"project": "*", "reason": "corrupt", "at": "t"}}, "stop-reason=marker-corrupt"),
        ({"*": {"project": "*", "reason": "other"}}, "stop-reason=marker-corrupt"),
        ({"*": {"project": "*"}}, "stop-reason=marker-corrupt"),
        ([], "stop-reason=marker-corrupt"),
        ({"x": "not an object"}, "stop-reason=marker-corrupt"),
        (
            {GUID: {"project": "p", "key": "p/T"}, "*": {"project": "*", "reason": "absent"}},
            "stop-reason=marker-absent",
        ),
    ],
)
def test_marker_stops(tmp_path: Path, rows: object, line: str) -> None:
    _inflight(tmp_path, rows)
    v = stop_verdict(tmp_path)
    assert (v.exit_code, v.line) == (EXIT_IN_FLIGHT, line)


def test_unparseable_inflight_file_is_marker_corrupt(tmp_path: Path) -> None:
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text("{not json", encoding="utf-8")
    assert stop_verdict(tmp_path).line == "stop-reason=marker-corrupt"


def test_local_row_shows_only_executor_and_run_id(tmp_path: Path) -> None:
    _inflight(tmp_path, {GUID: {"project": "p", "key": "p/T-secret", "started_at": "t"}})
    v = stop_verdict(tmp_path)
    assert (v.exit_code, v.line) == (
        EXIT_IN_FLIGHT,
        f"stop-reason=inflight-row executor=local run_id={GUID}",
    )


def test_row_values_outside_the_sweep_charset_print_as_question_mark(tmp_path: Path) -> None:
    _inflight(tmp_path, {"run id https://x/?t=1": {"project": "p", "executor": "a b"}})
    assert stop_verdict(tmp_path).line == "stop-reason=inflight-row executor=? run_id=?"


def test_remote_ledger_unreadable_stops(tmp_path: Path) -> None:
    _inflight(tmp_path, {})
    (tmp_path / LEDGER_FILENAME).write_text("{broken", encoding="utf-8")
    v = stop_verdict(tmp_path)
    assert (v.exit_code, v.line) == (EXIT_IN_FLIGHT, "stop-reason=remote-ledger-unreadable")


def test_interrupted_after_ledger_only_still_stops(tmp_path: Path) -> None:
    """Advisory 1 (msg-13502): the ledger was written, the inflight row and request were not."""
    _inflight(tmp_path, {})
    RemoteDispatchLedger(tmp_path).add(
        RemoteDispatch(run_id="r-1", executor="sg-proof-dev-01", thread_id="T")
    )
    v = stop_verdict(tmp_path)
    assert (v.exit_code, v.line) == (
        EXIT_IN_FLIGHT,
        "stop-reason=inflight-row executor=sg-proof-dev-01 run_id=r-1",
    )


def test_interrupted_after_inflight_row_still_stops(tmp_path: Path) -> None:
    """Advisory 1: ledger and inflight row written, request not sent."""
    _inflight(
        tmp_path, {"r-1": {"project": "p", "executor": "sg-proof-dev-01", "transport": "remote"}}
    )
    RemoteDispatchLedger(tmp_path).add(
        RemoteDispatch(run_id="r-1", executor="sg-proof-dev-01", thread_id="T")
    )
    v = stop_verdict(tmp_path)
    assert (v.exit_code, v.line) == (
        EXIT_IN_FLIGHT,
        "stop-reason=inflight-row executor=sg-proof-dev-01 run_id=r-1",
    )


def test_verdict_never_writes_either_file(tmp_path: Path) -> None:
    stop_verdict(tmp_path)
    assert list(tmp_path.iterdir()) == []
