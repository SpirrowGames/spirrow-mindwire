"""loop_runner's session board: claim records only under a checked turn isolation (v2 Obj-1-1)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.session_board import HolderNotice
from spirrow_mindwire.conductor.session_claim_store import ENV_SLOT_TURN_ID
from spirrow_mindwire.config import MindwireSettings
from spirrow_mindwire.loop_runner import (
    SESSION_BOARD_HOLDER_PREFIX,
    build_session_board,
    print_holder_notice,
)


class _Mcp:
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        raise AssertionError("not called")


def _settings(tmp_path: Path) -> MindwireSettings:
    return MindwireSettings.model_validate(
        {"paths": {"data_dir": str(tmp_path)}, "loop": {"repo_dir": str(tmp_path / "clone")}}
    )


@pytest.mark.parametrize("checked", [True, False])
def test_store_only_when_isolation_checked(tmp_path: Path, checked: bool) -> None:
    board = build_session_board(
        _settings(tmp_path), _Mcp(), project="p", isolation_checked=checked, environ={}
    )
    store = board._store
    if checked:
        assert store is not None
        assert store.directory == tmp_path / "state" / "session-board" / "claims"
    else:
        assert store is None


def test_turn_id_from_the_sweep(tmp_path: Path) -> None:
    board = build_session_board(
        _settings(tmp_path),
        _Mcp(),
        project="p",
        isolation_checked=False,
        environ={ENV_SLOT_TURN_ID: "20261206T002139Z-7bc69ee7"},
    )
    assert board._turn_id == "20261206T002139Z-7bc69ee7"
    blank = build_session_board(
        _settings(tmp_path), _Mcp(), project="p", isolation_checked=False, environ={}
    )
    assert blank._turn_id is None


def test_holder_notice_line(capsys: pytest.CaptureFixture[str]) -> None:
    print_holder_notice(
        HolderNotice(
            holder="h-1",
            classification="unknown",
            project="p",
            thread_id="T-1",
            identity="Heisenberg",
            claimant="c-1",
        )
    )
    out = capsys.readouterr().out.strip()
    assert out.startswith(SESSION_BOARD_HOLDER_PREFIX)
    payload = json.loads(out[len(SESSION_BOARD_HOLDER_PREFIX) :])
    assert payload["holder"] == "h-1" and payload["class"] == "unknown"
