"""``mindwire session-board-recover`` and its ``slot-recover`` hookup (v1 D-3, v2 Obj-1-3, v3)."""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import session_board_recover as sbr
from spirrow_mindwire.conductor.session_board import TOOL_DECLARE
from spirrow_mindwire.conductor.session_claim_store import ClaimRecord, ClaimStore
from spirrow_mindwire.session_board_recover import (
    RecoverChecks,
    RecoverOutcome,
    recover_row,
    recover_turn_rows,
)

UUID = "11111111-1111-4111-8111-111111111111"
TOKEN = "their-token"


class _OpenGuard:
    def secure_dir(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)

    def verify_dir(self, path: Path) -> None:
        pass

    def verify_file(self, path: Path) -> None:
        pass


class _ClosedGuard(_OpenGuard):
    def verify_dir(self, path: Path) -> None:
        from spirrow_mindwire.conductor.session_claim_store import ClaimStoreRefused

        raise ClaimStoreRefused(f"{path} grants access beyond its owner")


class Board:
    """Conclair's loop-row end rules: token first, ended_at written once, no row ⇒ ended row."""

    def __init__(
        self, *, ended: bool = False, token: str = TOKEN, answers: list[Any] | None = None
    ):
        self.ended = ended
        self.token = token
        self.answers = list(answers or [])
        self.calls: list[dict[str, Any]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        assert name == TOOL_DECLARE
        self.calls.append(dict(arguments))
        if self.answers:
            return self.answers.pop(0)
        if arguments["mindwire_session_id"] != self.token:
            return {
                "status": "conflict",
                "field": "mindwire_session_id",
                "reason": "session_id_mismatch",
            }
        if self.ended:
            return {"status": "conflict", "field": "ended_at", "reason": "already_set"}
        self.ended = True
        return {"status": "declared"}


def _record(**kw: Any) -> ClaimRecord:
    base: dict[str, Any] = {
        "cc_session_uuid": UUID,
        "project": "spirrow-magickit",
        "thread_id": "T-1",
        "identity": "Heisenberg",
        "mindwire_session_id": TOKEN,
        "hostname": "host-a",
        "conductor_pid": 4242,
        "conductor_create_time": 10.0,
        "turn_id": "turn-1",
    }
    base.update(kw)
    return ClaimRecord(**base)


def _checks(
    *,
    host: str = "host-a",
    alive: bool = False,
    naming: list[int] | None = None,
    held: set[str] | None = None,
    naming_unreadable: bool = False,
    held_unreadable: bool = False,
) -> RecoverChecks:
    return RecoverChecks(
        hostname=lambda: host,
        alive=lambda _p, _c: alive,
        naming=lambda _u: None if naming_unreadable else list(naming or []),
        held_turns=lambda: None if held_unreadable else set(held or set()),
    )


def _store(tmp_path: Path, record: ClaimRecord | None = None) -> ClaimStore:
    store = ClaimStore(tmp_path, guard=_OpenGuard())
    if record is not None:
        store.write(record)
    return store


def _run(store: ClaimStore, board: Board, checks: RecoverChecks, **kw: Any) -> Any:
    kw.setdefault("confirm_no_process", True)
    return asyncio.run(
        recover_row(store=store, uuid=UUID, mcp_factory=lambda: board, checks=checks, **kw)
    )


@pytest.mark.parametrize(
    ("kw", "checks", "needle"),
    [
        ({"confirm_no_process": False}, _checks(), "--confirm-no-process"),
        ({"project": "other"}, _checks(), "project"),
        ({}, _checks(host="host-b"), "host-a"),
        ({}, _checks(alive=True), "alive"),
        ({}, _checks(naming=[77]), "77"),
        ({}, _checks(naming_unreadable=True), "process list"),
        ({}, _checks(held={"turn-1"}), "slot-recover"),
        ({}, _checks(held_unreadable=True), "lease file"),
    ],
)
def test_refusals_touch_nothing(
    tmp_path: Path, kw: dict[str, Any], checks: RecoverChecks, needle: str
) -> None:
    store = _store(tmp_path, _record())
    board = Board()
    res = _run(store, board, checks, **kw)
    assert res.outcome is RecoverOutcome.REFUSED
    assert res.exit_code == 2
    assert needle in res.detail
    assert board.calls == []
    assert store.load(UUID) is not None
    assert TOKEN not in json.dumps(res.to_json())


def test_no_record_is_refused(tmp_path: Path) -> None:
    res = _run(_store(tmp_path), Board(), _checks())
    assert res.outcome is RecoverOutcome.REFUSED
    assert "Conclair" in res.detail


def test_unreadable_record_is_refused(tmp_path: Path) -> None:
    _store(tmp_path, _record())
    res = _run(ClaimStore(tmp_path, guard=_ClosedGuard()), Board(), _checks())
    assert res.outcome is RecoverOutcome.REFUSED


def test_a_lease_of_another_turn_does_not_block(tmp_path: Path) -> None:
    store = _store(tmp_path, _record())
    res = _run(store, Board(), _checks(held={"turn-2"}))
    assert res.outcome is RecoverOutcome.RECOVERED


def test_success_ends_the_row_with_the_record_token_and_removes_it(tmp_path: Path) -> None:
    store = _store(tmp_path, _record())
    board = Board()
    res = _run(store, board, _checks())
    assert res.outcome is RecoverOutcome.RECOVERED and res.exit_code == 0
    assert [(c["kind"], c["end_reason"], c["mindwire_session_id"]) for c in board.calls] == [
        ("end", "operator_recovered", TOKEN)
    ]
    assert board.calls[0]["source"] == "loop"
    assert store.load(UUID) is None


def test_rerun_after_end_landed_completes(tmp_path: Path) -> None:
    # A previous run's end landed, then it died before removing the record.
    store = _store(tmp_path, _record())
    res = _run(store, Board(ended=True), _checks())
    assert res.outcome is RecoverOutcome.RECOVERED
    assert res.detail == "already_ended"
    assert store.load(UUID) is None


def test_outcome_unknown_then_rerun(tmp_path: Path) -> None:
    store = _store(tmp_path, _record())
    board = Board(answers=[{"status": "outcome_unknown"}, {"status": "outcome_unknown"}])
    first = _run(store, board, _checks())
    assert first.outcome is RecoverOutcome.FAILED and first.exit_code == 1
    assert store.load(UUID) is not None
    board.ended = True  # one of those ends had landed
    assert _run(store, board, _checks()).outcome is RecoverOutcome.RECOVERED


@pytest.mark.parametrize(
    "answer",
    [
        {"status": "conflict", "field": "mindwire_session_id", "reason": "session_id_mismatch"},
        {"status": "conflict", "field": "ended_at", "reason": "immutable"},
        {"status": "conflict"},
        {"status": "unreachable"},
        {"status": "upstream_error"},
    ],
)
def test_other_answers_fail_and_keep_the_record(tmp_path: Path, answer: Any) -> None:
    store = _store(tmp_path, _record())
    res = _run(store, Board(answers=[answer]), _checks())
    assert res.outcome is RecoverOutcome.FAILED
    assert store.load(UUID) is not None


def test_wrong_token_never_succeeds(tmp_path: Path) -> None:
    store = _store(tmp_path, _record())
    res = _run(store, Board(ended=True, token="someone-else"), _checks())
    assert res.outcome is RecoverOutcome.FAILED
    assert store.load(UUID) is not None


def test_unreachable_magickit_fails(tmp_path: Path) -> None:
    store = _store(tmp_path, _record())

    def boom() -> Any:
        raise RuntimeError("MINDWIRE_MAGICKIT_MCP_URL unset")

    res = asyncio.run(
        recover_row(
            store=store, uuid=UUID, confirm_no_process=True, mcp_factory=boom, checks=_checks()
        )
    )
    assert res.outcome is RecoverOutcome.FAILED
    assert store.load(UUID) is not None


# --- slot-recover hookup -----------------------------------------------------------------------


def test_turn_rows_closes_only_that_turn_and_skips_its_own_lease(tmp_path: Path) -> None:
    store = _store(tmp_path, _record())
    other = "22222222-2222-4222-8222-222222222222"
    store.write(_record(cc_session_uuid=other, turn_id="turn-2"))
    board = Board()
    results = asyncio.run(
        recover_turn_rows(
            store=store,
            turn_id="turn-1",
            mcp_factory=lambda: board,
            checks=_checks(held={"turn-1"}),  # the lease slot-recover just handled
        )
    )
    assert [(r.uuid, r.outcome) for r in results] == [(UUID, RecoverOutcome.RECOVERED)]
    assert store.load(other) is not None


def test_turn_rows_still_refuses_a_live_session(tmp_path: Path) -> None:
    store = _store(tmp_path, _record())
    results = asyncio.run(
        recover_turn_rows(
            store=store, turn_id="turn-1", mcp_factory=Board, checks=_checks(naming=[9])
        )
    )
    assert [r.outcome for r in results] == [RecoverOutcome.REFUSED]
    assert store.load(UUID) is not None


def test_turn_rows_reports_an_unverifiable_directory(tmp_path: Path) -> None:
    _store(tmp_path, _record())
    results = asyncio.run(
        recover_turn_rows(
            store=ClaimStore(tmp_path, guard=_ClosedGuard()),
            turn_id="turn-1",
            mcp_factory=Board,
            checks=_checks(),
        )
    )
    assert [(r.uuid, r.outcome) for r in results] == [("*", RecoverOutcome.REFUSED)]


def test_turn_rows_reports_an_unreadable_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    bad = "33333333-3333-4333-8333-333333333333"
    store.directory.mkdir(parents=True, exist_ok=True)
    (store.directory / f"{bad}.json").write_text("{not json", encoding="utf-8")
    results = asyncio.run(
        recover_turn_rows(store=store, turn_id="turn-1", mcp_factory=Board, checks=_checks())
    )
    assert [(r.uuid, r.outcome) for r in results] == [(bad, RecoverOutcome.REFUSED)]
    assert "turn-1" in results[0].detail and "not established" in results[0].detail
    assert (store.directory / f"{bad}.json").exists()


def test_slot_recover_board_half_fails_on_an_unreadable_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    store = ClaimStore(tmp_path, guard=_OpenGuard())
    store.directory.mkdir(parents=True, exist_ok=True)
    (store.directory / f"{UUID}.json").write_text("{not json", encoding="utf-8")
    monkeypatch.setattr(sbr, "ClaimStore", lambda d: ClaimStore(d, guard=_OpenGuard()))
    monkeypatch.setattr(sbr, "_production_mcp", Board)
    assert sbr.recover_after_slot(tmp_path, "turn-1") == 1
    assert "not established" in capsys.readouterr().err


def test_real_cli_does_not_refuse_on_its_own_command_line(tmp_path: Path) -> None:
    """The documented invocation names the uuid; with the real process scan it is not refused
    as "still named" — here it goes on to end the row on a fake board and succeeds."""
    import socket
    import subprocess
    import sys

    from spirrow_mindwire.conductor.session_claim_store import default_guard

    try:
        guard = default_guard()
    except Exception:
        pytest.skip("owner-only access cannot be checked here")
    ClaimStore(tmp_path, guard=guard).write(
        _record(hostname=socket.gethostname(), conductor_pid=None, turn_id=None)
    )
    inner = (
        "import sys\n"
        "from spirrow_mindwire import session_board_recover as sbr\n"
        "class B:\n"
        "    async def call_tool(self, name, arguments):\n"
        "        return {'status': 'declared'}\n"
        "sbr._production_mcp = B\n"
        "from spirrow_mindwire.cli import main\n"
        "main(sys.argv[1:])\n"
    )
    launcher = (
        "import subprocess, sys; "
        f"sys.exit(subprocess.call([sys.executable, '-c', {inner!r}] + sys.argv[1:]))"
    )
    argv = [
        "session-board-recover",
        "--state-dir",
        str(tmp_path),
        "--uuid",
        UUID,
        "--confirm-no-process",
    ]
    out = subprocess.run(
        [sys.executable, "-c", launcher, *argv], capture_output=True, text=True, timeout=120
    )
    line = next(x for x in out.stdout.splitlines() if x.startswith(sbr.RECOVER_PREFIX))
    res = json.loads(line[len(sbr.RECOVER_PREFIX) :])
    assert res["outcome"] == "recovered", (res, out.stderr)
    assert out.returncode == 0
    assert ClaimStore(tmp_path, guard=guard).load(UUID) is None


def test_turn_rows_with_no_directory_is_empty(tmp_path: Path) -> None:
    results = asyncio.run(
        recover_turn_rows(
            store=ClaimStore(tmp_path), turn_id="turn-1", mcp_factory=Board, checks=_checks()
        )
    )
    assert results == []


def test_cli_parses_and_refuses_without_flag(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    sbr.add_parser(sub)
    args = parser.parse_args(
        ["session-board-recover", "--state-dir", str(tmp_path), "--uuid", UUID]
    )
    assert sbr.run(args) == 2
    out = capsys.readouterr().out
    assert out.startswith(sbr.RECOVER_PREFIX)
    assert json.loads(out[len(sbr.RECOVER_PREFIX) :])["outcome"] == "refused"


def test_slot_recover_runs_board_recover_for_the_lease_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from spirrow_mindwire import clone_slot_cli
    from spirrow_mindwire.clone_slot_finish import FinishOutcome, FinishResult

    calls: list[tuple[Path, str]] = []
    monkeypatch.setattr(clone_slot_cli, "_lease_turn", lambda s, r, sl: "turn-9")

    class FakeFinish:
        def __init__(self, **_kw: Any) -> None:
            pass

        def recover(self, *, slot: str, confirm_no_process: bool) -> FinishResult:
            return FinishResult(FinishOutcome.RELEASED)

    monkeypatch.setattr(clone_slot_cli, "SlotFinish", FakeFinish)

    def fake_after(state_dir: Path, turn_id: str) -> int:
        calls.append((state_dir, turn_id))
        return 1

    monkeypatch.setattr(sbr, "recover_after_slot", fake_after)
    args = argparse.Namespace(
        slots_root=tmp_path,
        repo="r",
        project="p",
        state_dir=tmp_path,
        slot="slot-01",
        confirm_no_process=True,
    )
    assert clone_slot_cli.run_recover(args) == clone_slot_cli.EXIT_FAILED
    assert calls == [(tmp_path, "turn-9")]

    calls.clear()
    args.confirm_no_process = False
    monkeypatch.setattr(
        FakeFinish,
        "recover",
        lambda self, *, slot, confirm_no_process: FinishResult(FinishOutcome.REFUSED),
    )
    assert clone_slot_cli.run_recover(args) == clone_slot_cli.EXIT_REFUSED
    assert calls == []
