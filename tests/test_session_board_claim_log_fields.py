"""``v=2`` claim lines: ``host=``, ``boot_id=`` and ``state_root=`` on every claim line, before the
free-text ``detail=`` (T-session-board-recover-without-claim-store v3 Obj-2-1 / Obj-2-2; gate
round 1 rulings msg-12153 items 2a / 3 / 5 / 7 / 11)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.boot_id import BOOT_ID_UNKNOWN
from spirrow_mindwire.conductor.session_board import (
    CLAIM_LINE_VERSION,
    TOOL_DECLARE,
    TOOL_LIST,
    SessionBoard,
    decode_state_root,
    encode_state_root,
)
from spirrow_mindwire.conductor.session_claim_store import ProcessFacts
from spirrow_mindwire.config import MindwireSettings
from spirrow_mindwire.loop_runner import build_session_board

MINE = "11111111-1111-4111-8111-111111111111"
OTHER = "22222222-2222-4222-8222-222222222222"
TOKEN = "secret-token-do-not-log"
#: The fields of a v=2 line, all before the free-text ``detail``.
FIELDS = re.compile(
    r"^session_board\.claim v=2 verdict=\S+ uuid=\S+ project=\S+ thread=\S+ identity=\S+ "
    r"host=(?P<host>\S+) boot_id=(?P<boot_id>\S+) state_root=(?P<state_root>\S+) "
    r"holders=\S+ holder_classes=\S+ detail=.*$"
)


def _facts() -> ProcessFacts:
    return ProcessFacts("host-a", os.getpid(), None, None)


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
    kw.setdefault("process_facts", _facts)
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
def test_every_verdict_line_carries_both_fields(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, mcp: Any
) -> None:
    caplog.set_level(logging.INFO)
    root = str(tmp_path / "mindwire data" / "state")
    os.makedirs(root)
    _run(_board(mcp(), state_root=root, boot_id=lambda: "win:44"))
    lines = _claim_lines(caplog)
    assert len(lines) == 1
    assert CLAIM_LINE_VERSION == "2"
    m = FIELDS.match(lines[0])
    assert m is not None, lines[0]
    assert m.group("host") == "host-a"
    assert m.group("boot_id") == "win:44"
    assert decode_state_root(m.group("state_root")) == os.path.realpath(root)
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
    m = FIELDS.match(_claim_lines(caplog)[0])
    assert m is not None
    assert m.group("boot_id") == BOOT_ID_UNKNOWN
    assert m.group("state_root") == "-"


def test_relative_state_root_is_logged_absolute(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling msg-12153 item 5: the claiming process logs the root made absolute against its own
    working directory, which a later reader cannot know."""
    caplog.set_level(logging.INFO)
    monkeypatch.chdir(tmp_path)
    (tmp_path / "data" / "state").mkdir(parents=True)
    _run(_board(_clear(), state_root=os.path.join("data", "state")))
    m = FIELDS.match(_claim_lines(caplog)[0])
    assert m is not None
    assert decode_state_root(m.group("state_root")) == os.path.realpath(tmp_path / "data" / "state")


def _no_host() -> ProcessFacts:
    raise OSError("no facts")


def test_unreadable_host_is_logged_missing_and_claim_unaffected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)
    claim = asyncio.run(_board(_clear(), process_facts=_no_host).claim("T-1", "Heisenberg"))
    assert claim.may_spawn
    m = FIELDS.match(_claim_lines(caplog)[0])
    assert m is not None and m.group("host") == "-"


def test_unencodable_state_root_is_logged_missing_and_claim_unaffected(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Gate round 1 Obj-7 (ruling msg-12153 item 7): a POSIX path holding a ``surrogateescape``
    byte cannot be percent-encoded; the claim still returns its verdict and the line says
    ``state_root=-``."""
    caplog.set_level(logging.INFO)
    root = "/tmp/\udcff/state"
    assert encode_state_root(root) == "-"
    claim = asyncio.run(_board(_clear(), state_root=root).claim("T-1", "Heisenberg"))
    assert claim.may_spawn
    m = FIELDS.match(_claim_lines(caplog)[0])
    assert m is not None and m.group("state_root") == "-"


def test_unresolvable_state_root_is_logged_missing_and_claim_unaffected(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """Gate round 3 Obj-1 (ruling msg-12192 item 1c): a root under a missing component cannot be
    resolved strictly, so the line says ``state_root=-`` and the claim still returns its
    verdict (recovery then fails ``no_lease`` closed)."""
    caplog.set_level(logging.INFO)
    root = os.path.join(str(tmp_path), "missing", "..", "state")
    claim = asyncio.run(_board(_clear(), state_root=root).claim("T-1", "Heisenberg"))
    assert claim.may_spawn
    m = FIELDS.match(_claim_lines(caplog)[0])
    assert m is not None and m.group("state_root") == "-"


@pytest.mark.skipif(os.name == "nt", reason="Win32 collapses `..` before it opens the path")
def test_state_root_through_a_regular_file_is_logged_missing(
    caplog: pytest.LogCaptureFixture, tmp_path: Path
) -> None:
    """Gate round 4 Obj-1 (ruling msg-12217 item b): ``<tmp>/file/../state`` with ``file`` a
    regular file is not walkable by the kernel, so the line says ``state_root=-`` even where
    CPython's strict ``realpath`` would resolve it; the claim still returns its verdict."""
    caplog.set_level(logging.INFO)
    (tmp_path / "state").mkdir()
    (tmp_path / "file").write_text("x", encoding="utf-8")
    root = os.path.join(str(tmp_path), "file", "..", "state")
    claim = asyncio.run(_board(_clear(), state_root=root).claim("T-1", "Heisenberg"))
    assert claim.may_spawn
    m = FIELDS.match(_claim_lines(caplog)[0])
    assert m is not None and m.group("state_root") == "-"


def test_state_root_the_kernel_disagrees_with_is_logged_missing(
    caplog: pytest.LogCaptureFixture, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling msg-12217 item (b), the class test on the claim side, on every platform: when
    ``realpath`` names another existing directory than the kernel walks, the line says
    ``state_root=-`` and the claim still returns its verdict."""
    caplog.set_level(logging.INFO)
    root = tmp_path / "state"
    decoy = tmp_path / "decoy"
    root.mkdir()
    decoy.mkdir()
    real = os.path.realpath

    def lying(p: Any, *args: Any, **kwargs: Any) -> str:
        return str(decoy) if os.fspath(p) == str(root) else real(p, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", lying)
    claim = asyncio.run(_board(_clear(), state_root=str(root)).claim("T-1", "Heisenberg"))
    assert claim.may_spawn
    m = FIELDS.match(_claim_lines(caplog)[0])
    assert m is not None and m.group("state_root") == "-"


def test_detail_cannot_supply_a_field(caplog: pytest.LogCaptureFixture) -> None:
    """Every evidence field precedes the free-text ``detail`` (ruling msg-12153 item 2a)."""
    caplog.set_level(logging.INFO)
    mcp = FakeMcp({TOOL_DECLARE: [{"status": "error"}] * 5})
    _run(_board(mcp, state_root=None))
    line = _claim_lines(caplog)[0]
    m = FIELDS.match(line)
    assert m is not None
    assert line.index(" detail=") > line.index(" state_root=") > line.index(" host=")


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
    """Ruling msg-12153 item 11: a real claim through the loop's composed board logs a ``v=2``
    line with ``<data_dir>/state`` (absolute) — the root its slot leases live under — and this
    host's name, whether or not the claim record store is wired."""
    import socket

    caplog.set_level(logging.INFO)
    settings = MindwireSettings.model_validate({"paths": {"data_dir": str(tmp_path)}})
    for checked in (True, False):
        caplog.clear()
        board = build_session_board(
            settings, _clear(), project="p", isolation_checked=checked, environ={}
        )
        claim = asyncio.run(board.claim("T-1", "Heisenberg"))
        lines = _claim_lines(caplog)
        assert len(lines) == 1, (checked, lines)
        m = FIELDS.match(lines[0])
        assert m is not None, lines[0]
        root = decode_state_root(m.group("state_root"))
        assert root is not None and os.path.isabs(root)
        assert root == os.path.realpath(tmp_path / "state")
        assert decode_state_root(m.group("host")) == socket.gethostname()
        assert claim.cc_session_uuid in lines[0]


@pytest.mark.parametrize("checked", [False, True])
def test_loop_wiring_creates_the_state_dir(tmp_path: Path, checked: bool) -> None:
    """Ruling msg-12198 (ii): a fresh data_dir with no ``state/`` gets one when the board is
    built, store or not, so the first claim's strict resolver finds the run's own state dir."""
    data_dir = tmp_path / "fresh"
    settings = MindwireSettings.model_validate({"paths": {"data_dir": str(data_dir)}})
    assert not (data_dir / "state").exists()
    board = build_session_board(
        settings, _clear(), project="p", isolation_checked=checked, environ={}
    )
    assert (data_dir / "state").is_dir()
    assert (board._store is not None) is checked


def test_loop_wiring_survives_an_uncreatable_state_dir(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Ruling msg-12198 (ii): if the state dir cannot be made (``data_dir`` is a regular file),
    building the board does not raise, and the claim logs ``state_root=-``."""
    caplog.set_level(logging.INFO)
    data_dir = tmp_path / "a-file"
    data_dir.write_text("x", encoding="utf-8")
    settings = MindwireSettings.model_validate({"paths": {"data_dir": str(data_dir)}})
    board = build_session_board(
        settings, _clear(), project="p", isolation_checked=False, environ={}
    )
    assert board._store is None
    claim = asyncio.run(board.claim("T-1", "Heisenberg"))
    lines = _claim_lines(caplog)
    assert len(lines) == 1 and claim.cc_session_uuid in lines[0]
    m = FIELDS.match(lines[0])
    assert m is not None and m.group("state_root") == "-"
