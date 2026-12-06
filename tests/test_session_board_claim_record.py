"""SessionBoard with a claim record store (T-session-board-row-orphaned-by-host-crash, v3).

Covers: record before start (D-1), the strict end reading (Obj-2-2), the start/end interleavings
under Conclair's loop-row rules (Obj-2-1), and the duplicate-holder classification (D-4).
"""

from __future__ import annotations

import asyncio
import itertools
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.session_board import (
    END_REASON_OPERATOR_RECOVERED,
    END_REASON_RUN_ENDED,
    HOLDER_LOCAL_ALIVE,
    HOLDER_LOCAL_DEAD,
    HOLDER_UNKNOWN,
    TOOL_DECLARE,
    TOOL_LIST,
    ClaimVerdict,
    EndOutcome,
    HolderNotice,
    SessionBoard,
    classify_end,
    declare_end,
)
from spirrow_mindwire.conductor.session_claim_store import (
    ClaimRecord,
    ClaimStore,
    ClaimStoreRefused,
    ProcessFacts,
)

MINE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
TOKEN = "secret-token-do-not-log"
FACTS = ProcessFacts(hostname="host-a", pid=4242, create_time=100.0, boot_time=1.0)


class _OpenGuard:
    def secure_dir(self, path: Path) -> None:
        path.mkdir(parents=True, exist_ok=True)

    def verify_dir(self, path: Path) -> None:
        pass

    def verify_file(self, path: Path) -> None:
        pass


class _RefusingGuard(_OpenGuard):
    def secure_dir(self, path: Path) -> None:
        raise ClaimStoreRefused(f"{path} grants access beyond its owner")


class ConclairBoard:
    """A fake board that follows Conclair's loop-row rules (plan_declare):

    rule 1 — a write to an existing loop row with a different token is ``session_id_mismatch``;
    rule 4 — an end on an ended row is ``conflict field=ended_at reason=already_set``;
    rule 5 — a start never clears a loop row's ``ended_at``;
    an end with no row inserts an ended row.
    """

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.list_answers: list[Any] = []

    def apply(self, args: dict[str, Any]) -> dict[str, Any]:
        uuid = args["cc_session_uuid"]
        row = self.rows.get(uuid)
        if row is None:
            self.rows[uuid] = {
                "cc_session_uuid": uuid,
                "thread_id": args["thread_id"],
                "identity": args["identity"],
                "token": args["mindwire_session_id"],
                "ended_at": "t" if args["kind"] == "end" else None,
            }
            return {"status": "declared"}
        if row["token"] != args["mindwire_session_id"]:
            return {
                "status": "conflict",
                "field": "mindwire_session_id",
                "reason": "session_id_mismatch",
            }
        if args["kind"] == "end":
            if row["ended_at"] is not None:
                return {"status": "conflict", "field": "ended_at", "reason": "already_set"}
            row["ended_at"] = "t"
        return {"status": "declared"}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        if name == TOOL_DECLARE:
            return self.apply(arguments)
        if self.list_answers:
            return self.list_answers.pop(0)
        return {
            "status": "listed",
            "items": [{k: v for k, v in r.items() if k != "token"} for r in self.rows.values()],
        }


class ScriptedMcp:
    def __init__(self, answers: list[Any]) -> None:
        self.answers = list(answers)
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        answer = self.answers.pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _store(tmp_path: Path, guard: Any = None) -> ClaimStore:
    return ClaimStore(tmp_path, guard=guard or _OpenGuard())


def _board(mcp: Any, store: ClaimStore | None, **kw: Any) -> SessionBoard:
    return SessionBoard(
        mcp,
        project="proj",
        uuid_factory=lambda: MINE,
        token_factory=lambda: TOKEN,
        claim_store=store,
        process_facts=lambda: FACTS,
        turn_id="turn-1",
        repo_dir="C:/slots/r/slot-01",
        **kw,
    )


# --- D-1: the record precedes the start ---------------------------------------------------------


def test_record_written_before_start(tmp_path: Path) -> None:
    store = _store(tmp_path)
    seen_at_start: list[ClaimRecord | None] = []

    class Spy(ConclairBoard):
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            if name == TOOL_DECLARE and arguments["kind"] == "start":
                seen_at_start.append(store.load(arguments["cc_session_uuid"]))
            return await super().call_tool(name, arguments)

    claim = asyncio.run(_board(Spy(), store).claim("T-1", "Heisenberg"))
    assert claim.verdict is ClaimVerdict.CLEAR
    record = seen_at_start[0]
    assert record is not None
    assert record.mindwire_session_id == TOKEN
    assert (record.hostname, record.conductor_pid, record.turn_id) == ("host-a", 4242, "turn-1")
    # Clear: the row stays open, and so does its record.
    assert store.load(MINE) is not None


def test_unwritable_record_sends_no_start(tmp_path: Path) -> None:
    board = ConclairBoard()
    claim = asyncio.run(
        _board(board, _store(tmp_path, _RefusingGuard())).claim("T-1", "Heisenberg")
    )
    assert claim.verdict is ClaimVerdict.UNDECLARED
    assert not claim.may_spawn
    assert board.calls == []
    assert TOKEN not in claim.detail


def test_without_store_nothing_is_written(tmp_path: Path) -> None:
    claim = asyncio.run(_board(ConclairBoard(), None).claim("T-1", "Heisenberg"))
    assert claim.verdict is ClaimVerdict.CLEAR
    assert not (tmp_path / "session-board").exists()


def test_run_end_removes_the_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    board = _board(ConclairBoard(), store)
    claim = asyncio.run(board.claim("T-1", "Heisenberg"))
    assert asyncio.run(board.end(claim, END_REASON_RUN_ENDED)) is True
    assert store.load(MINE) is None


def test_undeclared_start_keeps_the_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    mcp = ScriptedMcp([{"status": "outcome_unknown"}, {"status": "outcome_unknown"}])
    claim = asyncio.run(_board(mcp, store).claim("T-1", "Heisenberg"))
    assert claim.verdict is ClaimVerdict.UNDECLARED
    assert store.load(MINE) is not None


# --- Obj-2-2: the strict end reading ------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "outcome"),
    [
        ({"status": "declared"}, EndOutcome.ENDED),
        (
            {"status": "conflict", "field": "ended_at", "reason": "already_set"},
            EndOutcome.ALREADY_ENDED,
        ),
        ({"status": "conflict"}, EndOutcome.FAILED),
        ({"status": "conflict", "field": "ended_at"}, EndOutcome.FAILED),
        ({"status": "conflict", "field": "ended_at", "reason": "immutable"}, EndOutcome.FAILED),
        (
            {"status": "conflict", "field": "mindwire_session_id", "reason": "session_id_mismatch"},
            EndOutcome.FAILED,
        ),
        (
            {"status": "conflict", "field": "transcript_path", "reason": "already_set"},
            EndOutcome.FAILED,
        ),
        ({"status": "outcome_unknown"}, EndOutcome.FAILED),
        ({"status": "upstream_error"}, EndOutcome.FAILED),
        ({"status": "unreachable"}, EndOutcome.FAILED),
        ("declared", EndOutcome.FAILED),
    ],
)
def test_end_outcomes(payload: Any, outcome: EndOutcome) -> None:
    assert classify_end(payload) is outcome


def _end(mcp: Any) -> tuple[EndOutcome, str]:
    return asyncio.run(
        declare_end(
            mcp,
            project="proj",
            cc_session_uuid=MINE,
            mindwire_session_id=TOKEN,
            identity="Heisenberg",
            thread_id="T-1",
            end_reason=END_REASON_OPERATOR_RECOVERED,
        )
    )


def test_outcome_unknown_end_is_resent_once() -> None:
    mcp = ScriptedMcp([{"status": "outcome_unknown"}, {"status": "declared"}])
    assert _end(mcp)[0] is EndOutcome.ENDED
    mcp = ScriptedMcp([{"status": "outcome_unknown"}, {"status": "outcome_unknown"}])
    outcome, detail = _end(mcp)
    assert outcome is EndOutcome.FAILED
    assert len(mcp.calls) == 2
    assert TOKEN not in detail


def test_outcome_unknown_then_already_set_is_success() -> None:
    # The first end landed but its answer was lost: the resend reads already_set.
    board = ConclairBoard()
    board.apply(_start_args())
    board.apply(_end_args())
    mcp = ScriptedMcp([{"status": "outcome_unknown"}])

    class Then:
        calls = 0

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            Then.calls += 1
            if Then.calls == 1:
                return await mcp.call_tool(name, arguments)
            return board.apply(arguments)

    assert _end(Then())[0] is EndOutcome.ALREADY_ENDED


def test_crash_after_end_then_rerun_completes(tmp_path: Path) -> None:
    store = _store(tmp_path)
    board = ConclairBoard()
    sb = _board(board, store)
    claim = asyncio.run(sb.claim("T-1", "Heisenberg"))
    board.apply(_end_args())  # the earlier end landed; the process died before forgetting
    assert store.load(MINE) is not None
    assert asyncio.run(sb.end(claim, END_REASON_OPERATOR_RECOVERED)) is True
    assert store.load(MINE) is None


def test_wrong_token_is_never_success(tmp_path: Path) -> None:
    board = ConclairBoard()
    board.apply(_start_args())
    board.apply(_end_args())
    outcome, _ = asyncio.run(
        declare_end(
            board,
            project="proj",
            cc_session_uuid=MINE,
            mindwire_session_id="someone-else",
            identity="Heisenberg",
            thread_id="T-1",
            end_reason=END_REASON_OPERATOR_RECOVERED,
        )
    )
    assert outcome is EndOutcome.FAILED


def test_failed_end_keeps_the_record(tmp_path: Path) -> None:
    store = _store(tmp_path)
    sb = _board(ConclairBoard(), store)
    claim = asyncio.run(sb.claim("T-1", "Heisenberg"))
    sb._mcp = ScriptedMcp([{"status": "unreachable"}])
    assert asyncio.run(sb.end(claim, END_REASON_RUN_ENDED)) is False
    assert store.load(MINE) is not None


# --- Obj-2-1: start / end interleavings under Conclair's rules ----------------------------------


def _start_args() -> dict[str, Any]:
    return {
        "kind": "start",
        "cc_session_uuid": MINE,
        "mindwire_session_id": TOKEN,
        "identity": "Heisenberg",
        "thread_id": "T-1",
    }


def _end_args() -> dict[str, Any]:
    return {**_start_args(), "kind": "end", "end_reason": END_REASON_OPERATOR_RECOVERED}


@pytest.mark.parametrize(
    "order",
    sorted(set(itertools.permutations(["start", "start", "end"]))),
)
def test_every_order_of_two_starts_and_one_end_leaves_the_row_ended(
    order: tuple[str, ...],
) -> None:
    # A start resent once (START_ATTEMPTS=2) may land before or after the recover end, in any
    # order. Whatever the order, the end succeeds and the row ends and stays ended.
    board = ConclairBoard()
    end_outcome: EndOutcome | None = None
    for step in order:
        if step == "start":
            board.apply(_start_args())
        else:
            end_outcome = classify_end(board.apply(_end_args()))
    assert end_outcome is not None and end_outcome.row_ended
    assert board.rows[MINE]["ended_at"] is not None


def test_recover_before_start_committed_then_late_start() -> None:
    board = ConclairBoard()
    assert _end(board)[0] is EndOutcome.ENDED  # no row yet: inserted as ended
    board.apply(_start_args())  # the dead process's start arrives late
    assert board.rows[MINE]["ended_at"] is not None


# --- D-4: duplicate holders ---------------------------------------------------------------------


def _holder_record(uuid: str, hostname: str = "host-a", pid: int | None = 77) -> ClaimRecord:
    return ClaimRecord(
        cc_session_uuid=uuid,
        project="proj",
        thread_id="T-1",
        identity="Heisenberg",
        mindwire_session_id="their-token",
        hostname=hostname,
        conductor_pid=pid,
        conductor_create_time=5.0,
        turn_id="turn-0",
    )


@pytest.mark.parametrize(
    ("record", "alive", "expected"),
    [
        (_holder_record(OTHER), True, HOLDER_LOCAL_ALIVE),
        (_holder_record(OTHER), False, HOLDER_LOCAL_DEAD),
        (_holder_record(OTHER, hostname="host-b"), False, HOLDER_UNKNOWN),
        (_holder_record(OTHER, pid=None), False, HOLDER_UNKNOWN),
        (None, False, HOLDER_UNKNOWN),
    ],
)
def test_holder_classification(
    tmp_path: Path, record: ClaimRecord | None, alive: bool, expected: str
) -> None:
    store = _store(tmp_path)
    if record is not None:
        store.write(record)
    board = ConclairBoard()
    board.apply({**_start_args(), "cc_session_uuid": OTHER, "mindwire_session_id": "their-token"})
    notices: list[HolderNotice] = []
    sb = _board(board, store, holder_sink=notices.append, process_alive=lambda _p, _c: alive)
    claim = asyncio.run(sb.claim("T-1", "Heisenberg"))
    assert claim.verdict is ClaimVerdict.DUPLICATE
    assert claim.holder_classes == (expected,)
    if expected == HOLDER_LOCAL_ALIVE:
        assert notices == []
    else:
        assert [(n.holder, n.classification, n.claimant) for n in notices] == [
            (OTHER, expected, MINE)
        ]
        assert "their-token" not in str(notices[0].to_json())
    # The refused claim's own row is ended and its record removed; the holder's stays.
    assert store.load(MINE) is None
    assert (store.load(OTHER) is not None) == (record is not None)


def test_without_store_every_holder_is_unknown() -> None:
    board = ConclairBoard()
    board.apply({**_start_args(), "cc_session_uuid": OTHER, "mindwire_session_id": "x"})
    notices: list[HolderNotice] = []
    claim = asyncio.run(_board(board, None, holder_sink=notices.append).claim("T-1", "Heisenberg"))
    assert claim.holder_classes == (HOLDER_UNKNOWN,)
    assert [n.classification for n in notices] == [HOLDER_UNKNOWN]


def test_a_sink_that_raises_does_not_change_the_verdict() -> None:
    board = ConclairBoard()
    board.apply({**_start_args(), "cc_session_uuid": OTHER, "mindwire_session_id": "x"})

    def boom(_n: HolderNotice) -> None:
        raise RuntimeError("sink down")

    claim = asyncio.run(_board(board, None, holder_sink=boom).claim("T-1", "Heisenberg"))
    assert claim.verdict is ClaimVerdict.DUPLICATE


def test_list_tool_is_unchanged() -> None:
    assert TOOL_LIST == "session_list"
