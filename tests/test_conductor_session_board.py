"""SessionBoard: declare → confirm commit → list → compare (design v8, PR-B part 1)."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest

from spirrow_mindwire.conductor.session_board import (
    END_REASON_DUPLICATE,
    END_REASON_RUN_ENDED,
    START_ATTEMPTS,
    TOOL_DECLARE,
    TOOL_LIST,
    ClaimVerdict,
    SessionBoard,
    SessionClaim,
)

MINE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
TOKEN = "secret-token-do-not-log"


class FakeMcp:
    def __init__(self, answers: dict[str, list[Any]]) -> None:
        self._answers = {k: list(v) for k, v in answers.items()}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        answer = self._answers[name].pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _board(mcp: FakeMcp) -> SessionBoard:
    return SessionBoard(mcp, project="proj", uuid_factory=lambda: MINE, token_factory=lambda: TOKEN)


def _row(uuid: str, thread: str = "T-1", ended: str | None = None) -> dict[str, Any]:
    return {
        "cc_session_uuid": uuid,
        "thread_id": thread,
        "identity": "Heisenberg",
        "ended_at": ended,
        "source": "loop",
    }


def _claim(mcp: FakeMcp) -> SessionClaim:
    return asyncio.run(_board(mcp).claim("T-1", "Heisenberg"))


def _ends(mcp: FakeMcp) -> list[dict[str, Any]]:
    return [a for n, a in mcp.calls if n == TOOL_DECLARE and a["kind"] == "end"]


def test_clear_when_only_own_row_and_ended_or_other_thread_rows() -> None:
    mcp = FakeMcp(
        {
            TOOL_DECLARE: [{"status": "declared"}],
            TOOL_LIST: [
                {
                    "status": "listed",
                    "items": [
                        _row(MINE),
                        _row(OTHER, ended="2026-12-01T00:00:00Z"),
                        _row("33333333-3333-4333-8333-333333333333", thread="T-2"),
                    ],
                }
            ],
        }
    )
    claim = _claim(mcp)
    assert claim.verdict is ClaimVerdict.CLEAR
    assert claim.may_spawn
    assert _ends(mcp) == []
    start = mcp.calls[0][1]
    assert start == {
        "kind": "start",
        "cc_session_uuid": MINE,
        "project": "proj",
        "source": "loop",
        "mindwire_session_id": TOKEN,
        "identity": "Heisenberg",
        "thread_id": "T-1",
    }
    # The list is read only after the start was confirmed, and by identity.
    assert [n for n, _ in mcp.calls] == [TOOL_DECLARE, TOOL_LIST]
    assert mcp.calls[1][1] == {"project": "proj", "identity": "Heisenberg"}


def test_duplicate_when_another_unended_row_holds_same_thread_and_ends_own_row() -> None:
    mcp = FakeMcp(
        {
            TOOL_DECLARE: [{"status": "declared"}, {"status": "declared"}],
            TOOL_LIST: [{"status": "listed", "items": [_row(OTHER), _row(MINE)]}],
        }
    )
    claim = _claim(mcp)
    assert claim.verdict is ClaimVerdict.DUPLICATE
    assert claim.holders == (OTHER,)
    assert not claim.may_spawn
    (end,) = _ends(mcp)
    assert end["cc_session_uuid"] == MINE
    assert end["end_reason"] == END_REASON_DUPLICATE
    assert end["mindwire_session_id"] == TOKEN


def test_stale_read_when_own_row_missing_even_if_no_other_row() -> None:
    mcp = FakeMcp(
        {
            TOOL_DECLARE: [{"status": "declared"}, {"status": "declared"}],
            TOOL_LIST: [{"status": "listed", "items": []}],
        }
    )
    claim = _claim(mcp)
    assert claim.verdict is ClaimVerdict.STALE_READ
    assert not claim.may_spawn
    assert [e["end_reason"] for e in _ends(mcp)] == [END_REASON_DUPLICATE]


@pytest.mark.parametrize(
    "answer",
    [
        {"status": "conflict"},
        {"status": "upstream_error"},
        {"status": "unreachable"},
        {"nope": 1},
        "declared",
        RuntimeError("transport down"),
    ],
)
def test_unconfirmed_start_never_lists_never_spawns_never_ends(answer: Any) -> None:
    mcp = FakeMcp({TOOL_DECLARE: [answer]})
    claim = _claim(mcp)
    assert claim.verdict is ClaimVerdict.UNDECLARED
    assert not claim.may_spawn
    assert not claim.start_committed
    assert [n for n, _ in mcp.calls] == [TOOL_DECLARE]


def test_outcome_unknown_start_is_resent_with_same_uuid_then_gives_up() -> None:
    mcp = FakeMcp({TOOL_DECLARE: [{"status": "outcome_unknown"}] * START_ATTEMPTS})
    claim = _claim(mcp)
    assert claim.verdict is ClaimVerdict.UNDECLARED
    starts = [a for n, a in mcp.calls if n == TOOL_DECLARE]
    assert len(starts) == START_ATTEMPTS
    assert {a["cc_session_uuid"] for a in starts} == {MINE}


def test_outcome_unknown_then_declared_proceeds() -> None:
    mcp = FakeMcp(
        {
            TOOL_DECLARE: [{"status": "outcome_unknown"}, {"status": "declared"}],
            TOOL_LIST: [{"status": "listed", "items": [_row(MINE)]}],
        }
    )
    assert _claim(mcp).verdict is ClaimVerdict.CLEAR


@pytest.mark.parametrize(
    "answer",
    [
        {"status": "upstream_error"},
        {"status": "unreachable"},
        {"status": "listed"},
        {"status": "listed", "items": ["not-a-row"]},
        RuntimeError("transport down"),
    ],
)
def test_unreadable_list_does_not_spawn_and_ends_own_row(answer: Any) -> None:
    mcp = FakeMcp(
        {
            TOOL_DECLARE: [{"status": "declared"}, {"status": "declared"}],
            TOOL_LIST: [answer],
        }
    )
    claim = _claim(mcp)
    assert claim.verdict is ClaimVerdict.UNREADABLE
    assert not claim.may_spawn
    assert claim.start_committed
    assert [e["end_reason"] for e in _ends(mcp)] == [END_REASON_DUPLICATE]


@pytest.mark.parametrize(
    "answer", [{"status": "conflict"}, {"status": "outcome_unknown"}, RuntimeError("x")]
)
def test_end_true_only_on_declared(answer: Any) -> None:
    ok = FakeMcp(
        {
            TOOL_DECLARE: [{"status": "declared"}, {"status": "declared"}],
            TOOL_LIST: [{"status": "listed", "items": [_row(MINE)]}],
        }
    )
    board = _board(ok)
    claim = asyncio.run(board.claim("T-1", "Heisenberg"))
    assert asyncio.run(board.end(claim, END_REASON_RUN_ENDED)) is True
    bad = FakeMcp({TOOL_DECLARE: [answer]})
    assert asyncio.run(_board(bad).end(claim, END_REASON_RUN_ENDED)) is False


def test_private_token_never_logged_nor_in_repr(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    mcp = FakeMcp(
        {
            TOOL_DECLARE: [{"status": "declared"}, {"status": "conflict"}],
            TOOL_LIST: [{"status": "listed", "items": [_row(OTHER), _row(MINE)]}],
        }
    )
    claim = _claim(mcp)
    assert TOKEN not in repr(claim)
    assert TOKEN not in caplog.text
    assert MINE in caplog.text


class EchoingMcp:
    """An MCP caller whose every failure echoes the request arguments into the message."""

    def __init__(self, answers: dict[str, list[Any]]) -> None:
        self._answers = {k: list(v) for k, v in answers.items()}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        answer = self._answers[name].pop(0)
        if answer is None:
            raise RuntimeError(f"{name} failed for {arguments!r}")
        return answer


@pytest.mark.parametrize(
    "answers",
    [
        # start raises (every attempt) → UNDECLARED, nothing else called
        {TOOL_DECLARE: [None] * START_ATTEMPTS, TOOL_LIST: []},
        # start commits, list raises → UNREADABLE, then the end raises too
        {TOOL_DECLARE: [{"status": "declared"}, None], TOOL_LIST: [None]},
    ],
    ids=["start-raises", "list-and-end-raise"],
)
def test_token_not_logged_on_echoing_exception(
    caplog: pytest.LogCaptureFixture, answers: dict[str, list[Any]]
) -> None:
    caplog.set_level(logging.DEBUG)
    mcp = EchoingMcp(answers)
    board = SessionBoard(
        mcp, project="proj", uuid_factory=lambda: MINE, token_factory=lambda: TOKEN
    )
    claim = asyncio.run(board.claim("T-1", "Heisenberg"))
    assert not claim.may_spawn
    # an end whose call raises (echoing the token-bearing request) is unconfirmed, not logged raw
    ender = SessionBoard(EchoingMcp({TOOL_DECLARE: [None]}), project="proj")
    assert asyncio.run(ender.end(claim, END_REASON_RUN_ENDED)) is False
    assert TOKEN not in caplog.text
    assert TOKEN not in claim.detail
    assert TOKEN not in repr(claim)
    assert "RuntimeError" in caplog.text
    assert MINE in caplog.text


def test_blank_project_refused() -> None:
    with pytest.raises(ValueError):
        SessionBoard(FakeMcp({}), project="  ")
