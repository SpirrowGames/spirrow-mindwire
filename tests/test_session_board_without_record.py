"""PR-B of T-session-board-recover-without-claim-store: ``--list-open`` and the evidence dry-run.

Design v3 msg-11741 (tests listed there), go msg-11742; scope msg-11998, go msg-11999; built on
PR #691's shared reader per msg-12027. Every refusal case of v2 Obj-1-5 / v3 is one test here.
"""

from __future__ import annotations

import argparse
import asyncio
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

import spirrow_mindwire
from spirrow_mindwire import session_board_recover as sbr
from spirrow_mindwire.conductor.session_board import TOOL_LIST, encode_state_root
from spirrow_mindwire.session_board_without_record import (
    RUN_ENDED_PROVEN,
    RUN_ENDED_UNPROVEN,
    ClaimLine,
    DryRunChecks,
    dry_run,
    list_open,
    parse_claim_line,
    read_claim_lines,
    run_ended_verdict,
)

UUID = "0f0e0d0c-0000-4000-8000-000000000001"
PROJECT = "spirrow-mindwire"
THREAD = "T-x"
IDENTITY = "Heisenberg"
BOOT_THEN = "11111111-1111-4111-8111-111111111111"
BOOT_NOW = "22222222-2222-4222-8222-222222222222"


def _line_text(
    *,
    uuid: str = UUID,
    verdict: str = "clear",
    thread: str = THREAD,
    boot_id: str | None = BOOT_THEN,
    state_root: str | None = None,
    detail: str = "-",
) -> str:
    base = (
        "INFO:spirrow_mindwire.conductor.session_board:session_board.claim "
        f"verdict={verdict} uuid={uuid} project={PROJECT} thread={thread} identity={IDENTITY} "
        f"holders=- holder_classes=- detail={detail}"
    )
    if boot_id is None:
        return base
    return f"{base} boot_id={boot_id} state_root={encode_state_root(state_root)}"


class SpyBoard:
    """A board that answers ``session_list`` and records every call (a write would show up)."""

    def __init__(self, items: list[Mapping[str, Any]] | None, *, fail: bool = False) -> None:
        self.items = items
        self.fail = fail
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        if self.fail:
            raise RuntimeError("down")
        return {"status": "listed", "items": self.items or []}


def _row(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "cc_session_uuid": UUID,
        "project": PROJECT,
        "thread_id": THREAD,
        "identity": IDENTITY,
        "source": "loop",
        "started_at": "2026-12-06T00:00:00Z",
        "ended_at": None,
    }
    row.update(over)
    return row


def _checks(
    state_dir: Path,
    *,
    lines: list[ClaimLine] | None = None,
    naming: list[int] | None = None,
    threads: set[str] | None = None,
    current: str = BOOT_NOW,
    boot_time: float | None = None,
) -> DryRunChecks:
    if lines is None:
        lines = [parse_claim_line(_line_text(state_root=str(state_dir)))]  # type: ignore[list-item]
    return DryRunChecks(
        claim_lines=lambda _u: lines,
        naming=lambda _u: [] if naming is None else naming,
        lease_threads=lambda _r: set() if threads is None else threads,
        current_boot_id=lambda: current,
        boot_time=lambda: boot_time,
    )


def _dry(board: SpyBoard, state_dir: Path, checks: DryRunChecks) -> dict[str, Any]:
    return asyncio.run(
        dry_run(board, project=PROJECT, uuid=UUID, state_dir=state_dir, checks=checks)
    )


# --- the claim line ----------------------------------------------------------------------------


def test_parse_claim_line_old_and_new(tmp_path: Path) -> None:
    root = str(tmp_path / "with space" / "state")
    new = parse_claim_line(_line_text(state_root=root, detail="a b=c boot_id=x"))
    assert new is not None
    assert (new.verdict, new.uuid, new.thread_id) == ("clear", UUID, THREAD)
    assert new.boot_id == BOOT_THEN
    assert new.state_root == root
    old = parse_claim_line(_line_text(boot_id=None))
    assert old is not None
    assert old.boot_id is None and old.state_root is None
    assert parse_claim_line("INFO:other line") is None


def test_read_claim_lines_from_conductor_logs(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "conductor-2026-12-06.log").write_text(
        _line_text() + "\nnoise\n" + _line_text(uuid="other") + "\n", encoding="utf-8"
    )
    (logs / "unrelated.log").write_text(_line_text(), encoding="utf-8")
    found = read_claim_lines(logs, {UUID, "absent"})
    assert found is not None
    assert len(found[UUID]) == 1 and found[UUID][0].source == "conductor-2026-12-06.log"
    assert found["absent"] == []
    assert read_claim_lines(tmp_path / "missing", {UUID}) is None


# --- evidence 4: boot id ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("logged", "current", "expected"),
    [
        (BOOT_THEN, BOOT_NOW, RUN_ENDED_PROVEN),
        (BOOT_THEN, BOOT_THEN, RUN_ENDED_UNPROVEN),  # same boot
        (None, BOOT_NOW, RUN_ENDED_UNPROVEN),  # no line / line before this change
        ("unknown", BOOT_NOW, RUN_ENDED_UNPROVEN),  # logged side unreadable
        (BOOT_THEN, "unknown", RUN_ENDED_UNPROVEN),  # current side unreadable (msg-11742)
        (BOOT_THEN, "", RUN_ENDED_UNPROVEN),
        ("win:43", "win:44", RUN_ENDED_UNPROVEN),  # Windows not shown (msg-11998 item 2)
        (BOOT_THEN, "win:44", RUN_ENDED_UNPROVEN),
    ],
)
def test_run_ended_is_fail_closed(logged: str | None, current: str, expected: str) -> None:
    assert run_ended_verdict(logged, current)[0] == expected


# --- the dry-run --------------------------------------------------------------------------------


def test_dry_run_all_evidence_holds(tmp_path: Path) -> None:
    board = SpyBoard([_row()])
    rep = _dry(board, tmp_path, _checks(tmp_path))
    assert rep["would_close"] is True, rep
    assert rep["failed"] == []
    assert rep["evidence"]["run_ended"]["run_ended"] == RUN_ENDED_PROVEN
    assert rep["dry_run"] is True


def test_fifty_minutes_after_boot_but_same_boot_id_is_unproven(tmp_path: Path) -> None:
    """v3 Obj-2-1's example: the clock says the host booted 50 min after the row started, but
    the boot id is the claim's own — the time comparison is an observation, never evidence."""
    board = SpyBoard([_row(started_at="2026-12-06T00:00:00Z")])
    booted_50_min_later = 1796518200.0  # 2026-12-06T00:50:00Z
    rep = _dry(board, tmp_path, _checks(tmp_path, current=BOOT_THEN, boot_time=booted_50_min_later))
    ended = rep["evidence"]["run_ended"]
    assert ended["run_ended"] == RUN_ENDED_UNPROVEN
    assert ended["observed"]["boot_time"].startswith("2026-12-06T00:50")
    assert rep["would_close"] is False and rep["failed"] == ["run_ended"]


@pytest.mark.parametrize(
    ("board", "lines", "failed"),
    [
        (SpyBoard(None, fail=True), None, "row_open"),  # board unreadable
        (SpyBoard([]), None, "row_open"),  # no row
        (SpyBoard([_row(ended_at="2026-12-07T00:00:00Z")]), None, "row_open"),
        (SpyBoard([_row(source="interactive")]), None, "row_open"),
        (SpyBoard([_row(thread_id="T-other")]), None, "row_open"),  # line names another thread
    ],
)
def test_row_open_refusals(
    tmp_path: Path, board: SpyBoard, lines: list[ClaimLine] | None, failed: str
) -> None:
    rep = _dry(board, tmp_path, _checks(tmp_path, lines=lines))
    assert failed in rep["failed"]
    assert rep["would_close"] is False


def test_logs_unreadable_or_no_line_or_two_lines_refuse(tmp_path: Path) -> None:
    one = parse_claim_line(_line_text(state_root=str(tmp_path)))
    assert one is not None
    refused = parse_claim_line(_line_text(verdict="duplicate", state_root=str(tmp_path)))
    assert refused is not None
    for lines in ([], [refused], [one, one]):
        rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=lines))
        assert {"row_open", "no_lease", "run_ended"} <= set(rep["failed"]), lines
    unreadable = DryRunChecks(
        claim_lines=lambda _u: None,
        naming=lambda _u: [],
        lease_threads=lambda _r: set(),
        current_boot_id=lambda: BOOT_NOW,
        boot_time=lambda: None,
    )
    rep = _dry(SpyBoard([_row()]), tmp_path, unreadable)
    assert "row_open" in rep["failed"] and rep["would_close"] is False


def test_process_evidence_refusals(tmp_path: Path) -> None:
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, naming=[4242]))
    assert rep["failed"] == ["no_process"]
    assert rep["evidence"]["no_process"]["pids"] == [4242]
    unreadable = _checks(tmp_path)
    unreadable = DryRunChecks(
        claim_lines=unreadable.claim_lines,
        naming=lambda _u: None,
        lease_threads=unreadable.lease_threads,
        current_boot_id=unreadable.current_boot_id,
        boot_time=unreadable.boot_time,
    )
    assert _dry(SpyBoard([_row()]), tmp_path, unreadable)["failed"] == ["no_process"]


def test_lease_evidence_refusals(tmp_path: Path) -> None:
    # The line names another state root than --state-dir.
    other = parse_claim_line(_line_text(state_root=str(tmp_path / "elsewhere")))
    assert other is not None
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=[other]))
    assert rep["failed"] == ["no_lease"]
    # A line written before state_root existed names none.
    old = parse_claim_line(_line_text(boot_id=None))
    assert old is not None
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=[old]))
    assert {"no_lease", "run_ended"} == set(rep["failed"])
    # The store is unreadable.
    base = _checks(tmp_path)
    unreadable = DryRunChecks(
        claim_lines=base.claim_lines,
        naming=base.naming,
        lease_threads=lambda _r: None,
        current_boot_id=base.current_boot_id,
        boot_time=base.boot_time,
    )
    assert _dry(SpyBoard([_row()]), tmp_path, unreadable)["failed"] == ["no_lease"]
    # A lease on the row's thread is held.
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, threads={THREAD}))
    assert rep["failed"] == ["no_lease"]


def test_lease_store_read_from_the_lines_state_root(tmp_path: Path) -> None:
    seen: list[Path] = []
    base = _checks(tmp_path)
    checks = DryRunChecks(
        claim_lines=base.claim_lines,
        naming=base.naming,
        lease_threads=lambda r: seen.append(r) or set(),  # type: ignore[func-returns-value]
        current_boot_id=base.current_boot_id,
        boot_time=base.boot_time,
    )
    _dry(SpyBoard([_row()]), tmp_path, checks)
    assert seen == [tmp_path]


def test_current_boot_id_reader_raising_is_unproven(tmp_path: Path) -> None:
    base = _checks(tmp_path)

    def boom() -> str:
        raise OSError("no")

    checks = DryRunChecks(
        claim_lines=base.claim_lines,
        naming=base.naming,
        lease_threads=base.lease_threads,
        current_boot_id=boom,
        boot_time=base.boot_time,
    )
    rep = _dry(SpyBoard([_row()]), tmp_path, checks)
    assert rep["evidence"]["run_ended"]["run_ended"] == RUN_ENDED_UNPROVEN


def test_dry_run_never_writes(tmp_path: Path) -> None:
    """Every outcome, passing or refused: the only MCP call is the ``session_list`` read."""
    cases = [
        (SpyBoard([_row()]), _checks(tmp_path)),
        (SpyBoard([_row()]), _checks(tmp_path, naming=[1])),
        (SpyBoard([_row()]), _checks(tmp_path, current=BOOT_THEN)),
        (SpyBoard([]), _checks(tmp_path)),
        (SpyBoard(None, fail=True), _checks(tmp_path)),
    ]
    for board, checks in cases:
        _dry(board, tmp_path, checks)
        assert [name for name, _ in board.calls] == [TOOL_LIST]


# --- --list-open --------------------------------------------------------------------------------


def test_list_open_splits_by_host_and_keeps_old_rows() -> None:
    mine = _row(cc_session_uuid="mine", started_at="2026-12-13T00:00:00Z")  # young: kept
    old = _row(cc_session_uuid="old-line")  # claimed before boot_id existed
    foreign = _row(cc_session_uuid="foreign")
    ended = _row(cc_session_uuid="ended", ended_at="2026-12-07T00:00:00Z")
    human = _row(cc_session_uuid="human", source="interactive")
    board = SpyBoard([mine, old, foreign, ended, human])
    new_line = parse_claim_line(_line_text(uuid="mine"))
    old_line = parse_claim_line(_line_text(uuid="old-line", boot_id=None))

    def lines(uuids: set[str]) -> dict[str, list[ClaimLine]]:
        assert uuids == {"mine", "old-line", "foreign"}
        return {"mine": [new_line], "old-line": [old_line], "foreign": []}  # type: ignore[list-item]

    rep = asyncio.run(
        list_open(
            board,
            [PROJECT],
            claim_lines=lines,
            load_record=lambda _u: None,
            here="host-a",
            alive=lambda _p, _c: False,
        )
    )
    assert [r["uuid"] for r in rep["rows"]] == ["mine", "old-line"]
    assert rep["rows"][1]["claim_line"]["boot_id"] is None
    assert [r["uuid"] for r in rep["unattributed"]] == ["foreign"]
    assert rep["logs_readable"] is True
    assert [name for name, _ in board.calls] == [TOOL_LIST]


def test_list_open_unreadable_logs_and_project() -> None:
    class Boards:
        def __init__(self) -> None:
            self.calls: list[str] = []

        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            self.calls.append(arguments["project"])
            if arguments["project"] == "bad":
                raise RuntimeError("down")
            return {"status": "listed", "items": [_row()]}

    rep = asyncio.run(
        list_open(
            Boards(),
            ["bad", PROJECT],
            claim_lines=lambda _u: None,
            load_record=lambda _u: None,
            here="host-a",
            alive=lambda _p, _c: False,
        )
    )
    assert rep["unreadable"] == [{"project": "bad", "detail": "list raised RuntimeError"}]
    assert rep["logs_readable"] is False
    assert rep["rows"] == [] and [r["uuid"] for r in rep["unattributed"]] == [UUID]


def test_list_open_project_timeout() -> None:
    class Stalls:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            if arguments["project"] == "slow":
                await asyncio.sleep(10)
            return {"status": "listed", "items": []}

    rep = asyncio.run(
        list_open(
            Stalls(),
            ["slow", PROJECT],
            claim_lines=lambda _u: {},
            load_record=lambda _u: None,
            here="h",
            alive=lambda _p, _c: False,
            per_project_timeout_s=0.05,
        )
    )
    assert rep["unreadable"] == [{"project": "slow", "detail": "list timed out"}]


# --- the CLI ------------------------------------------------------------------------------------


def _parse(argv: list[str]) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    sbr.add_parser(sub)
    return parser.parse_args(["session-board-recover", *argv])


@pytest.mark.parametrize(
    "argv",
    [
        ["--list-open", "--without-claim-record", "--project", "p"],
        ["--list-open"],  # no project
        ["--without-claim-record", "--project", "p", "--uuid", UUID],  # no --dry-run
        ["--without-claim-record", "--dry-run", "--project", "p"],  # no uuid
        ["--without-claim-record", "--dry-run", "--project", "p", "--project", "q", "--uuid", UUID],
        ["--dry-run", "--uuid", UUID],  # dry-run without --without-claim-record
        ["--project", "p"],  # the record path without --uuid
    ],
)
def test_cli_flag_combinations(tmp_path: Path, argv: list[str]) -> None:
    assert sbr.run(_parse(["--state-dir", str(tmp_path), *argv])) == sbr.EXIT_REFUSED


# --- the invariant evidence 4 rests on (v2 Obj-1-2) ---------------------------------------------


def test_claim_uuid_is_fresh_and_nothing_resumes_a_session_by_uuid() -> None:
    """A row's uuid is drawn per claim, and no launch argument resumes an existing session, so
    once the claiming run is gone no process can come back under the same uuid. If either
    changes, the dry-run's evidence has to be revisited."""
    root = Path(spirrow_mindwire.__file__).parent
    board_src = (root / "conductor" / "session_board.py").read_text(encoding="utf-8")
    assert "uuid_factory or (lambda: str(uuid.uuid4()))" in board_src
    assert "cc_uuid = self._uuid_factory()" in board_src
    resume = re.compile(r"""["']--(resume|continue)["']|\bresume\s*=|continue_conversation""")
    hits = [
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if resume.search(p.read_text(encoding="utf-8"))
    ]
    assert hits == []
