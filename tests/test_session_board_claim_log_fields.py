"""``boot_id=`` and ``state_root=`` on every claim line (T-session-board-recover-without-claim-store
v3 Obj-2-1 / Obj-2-2)."""

from __future__ import annotations

import asyncio
import logging
import re
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.boot_id import BOOT_ID_UNKNOWN
from spirrow_mindwire.conductor.session_board import (
    TOOL_DECLARE,
    TOOL_LIST,
    SessionBoard,
    decode_state_root,
    encode_state_root,
)
from spirrow_mindwire.config import MindwireSettings
from spirrow_mindwire.loop_runner import build_session_board

MINE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
TOKEN = "secret-token-do-not-log"
TAIL = re.compile(r" boot_id=(\S+) state_root=(\S+)$")


class FakeMcp:
    def __init__(self, answers: dict[str, list[Any]]) -> None:
        self._answers = {k: list(v) for k, v in answers.items()}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        answer = self._answers[name].pop(0)
        if isinstance(answer, BaseException):
            raise answer
        return answer


def _row(uuid: str) -> dict[str, Any]:
    return {"cc_session_uuid": uuid, "thread_id": "T-1", "ended_at": None, "source": "loop"}


def _clear() -> FakeMcp:
    return FakeMcp(
        {
            TOOL_DECLARE: [{"status": "declared"}],
            TOOL_LIST: [{"status": "listed", "items": [_row(MINE)]}],
        }
    )


def _claim_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if "session_board.claim " in r.getMessage()]


def _run(board: SessionBoard) -> None:
    asyncio.run(board.claim("T-1", "Heisenberg"))


def _board(mcp: FakeMcp, **kw: Any) -> SessionBoard:
    return SessionBoard(
        mcp, project="proj", uuid_factory=lambda: MINE, token_factory=lambda: TOKEN, **kw
    )


@pytest.mark.parametrize(
    "mcp",
    [
        _clear,
        lambda: FakeMcp(
            {
                TOOL_DECLARE: [{"status": "declared"}, {"status": "declared"}],
                TOOL_LIST: [{"status": "listed", "items": [_row(MINE), _row(OTHER)]}],
            }
        ),
        lambda: FakeMcp({TOOL_DECLARE: [{"status": "error"}] * 5}),
    ],
    ids=["clear", "duplicate", "undeclared"],
)
def test_every_verdict_line_carries_both_fields(caplog: pytest.LogCaptureFixture, mcp: Any) -> None:
    caplog.set_level(logging.INFO)
    root = r"C:\Program Files\mindwire data\state"
    _run(_board(mcp(), state_root=root, boot_id=lambda: "win:44"))
    lines = _claim_lines(caplog)
    assert len(lines) == 1
    m = TAIL.search(lines[0])
    assert m is not None, lines[0]
    assert m.group(1) == "win:44"
    assert decode_state_root(m.group(2)) == root
    assert TOKEN not in caplog.text


def _boom() -> str:
    raise OSError("unreadable")


@pytest.mark.parametrize("reader", [_boom, lambda: "", lambda: "a b", lambda: None])
def test_unreadable_boot_id_is_logged_unknown_and_claim_unaffected(
    caplog: pytest.LogCaptureFixture, reader: Any
) -> None:
    """A boot id that cannot be read is ``unknown`` on the line, and never changes the verdict."""
    caplog.set_level(logging.INFO)
    board = _board(_clear(), boot_id=reader)
    claim = asyncio.run(board.claim("T-1", "Heisenberg"))
    assert claim.may_spawn
    m = TAIL.search(_claim_lines(caplog)[0])
    assert m is not None
    assert m.group(1) == BOOT_ID_UNKNOWN
    assert m.group(2) == "-"


@pytest.mark.parametrize(
    "root",
    [
        "/var/lib/mindwire/state",
        r"C:\Users\svc mindwire\AppData\Local\mindwire\state",
        "/odd/a=b%c d\tx",
        "",
        None,
    ],
)
def test_state_root_round_trips(root: str | None) -> None:
    encoded = encode_state_root(root)
    assert encoded and not any(c.isspace() for c in encoded) and "=" not in encoded
    assert decode_state_root(encoded) == (root if root and root.strip() else None)


def test_loop_wiring_logs_the_conductor_state_dir(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """The loop's board logs ``<data_dir>/state`` — the root its slot leases live under —
    whether or not the claim record store is wired."""
    settings = MindwireSettings.model_validate({"paths": {"data_dir": str(tmp_path)}})
    for checked in (True, False):
        board = build_session_board(
            settings, _clear(), project="p", isolation_checked=checked, environ={}
        )
        assert board._state_root == str(tmp_path / "state")
