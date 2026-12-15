"""PR-B of T-session-board-recover-without-claim-store: ``--list-open`` and the evidence dry-run.

Design v3 msg-11741 (tests listed there), go msg-11742; scope msg-11998, go msg-11999; built on
PR #691's shared reader per msg-12027. Every refusal case of v2 Obj-1-5 / v3 is one test here.
"""

from __future__ import annotations

import argparse
import asyncio
import dataclasses
import json
import logging
import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

import spirrow_mindwire
from spirrow_mindwire import session_board_recover as sbr
from spirrow_mindwire.conductor import session_board as session_board_module
from spirrow_mindwire.conductor.session_board import (
    TOOL_DECLARE,
    TOOL_LIST,
    SessionBoard,
    encode_state_root,
)
from spirrow_mindwire.session_board_without_record import (
    HOST_PREMISE,
    RUN_ENDED_PROVEN,
    RUN_ENDED_UNPROVEN,
    ClaimLine,
    DryRunChecks,
    dry_run,
    lease_threads_at,
    list_open,
    parse_claim_line,
    read_claim_lines,
    run_ended_verdict,
)

UUID = "0f0e0d0c-0000-4000-8000-000000000001"
PROJECT = "spirrow-mindwire"
THREAD = "T-x"
IDENTITY = "Heisenberg"
# Letters a-f, so ``.upper()`` really changes the spelling (gate round 2 Obj-5).
BOOT_THEN = "1a2b3c4d-5e6f-4a1b-8c2d-3e4f5a6b7c8d"
BOOT_NOW = "f9e8d7c6-b5a4-4f3e-9d2c-1b0a9f8e7d6c"
HOST = "host-a"
PREFIX = "INFO:spirrow_mindwire.conductor.session_board:"


def _line_text(
    *,
    uuid: str = UUID,
    verdict: str = "clear",
    thread: str = THREAD,
    boot_id: str | None = BOOT_THEN,
    state_root: str | None = None,
    host: str | None = HOST,
    detail: str = "-",
) -> str:
    """A ``v=2`` claim line as ``_log_claim`` writes it; ``boot_id=None`` gives a legacy line."""
    if boot_id is None:
        return (
            f"{PREFIX}session_board.claim verdict={verdict} uuid={uuid} project={PROJECT} "
            f"thread={thread} identity={IDENTITY} holders=- holder_classes=- detail={detail}"
        )
    return (
        f"{PREFIX}session_board.claim v=2 verdict={verdict} uuid={uuid} project={PROJECT} "
        f"thread={thread} identity={IDENTITY} host={encode_state_root(host)} boot_id={boot_id} "
        f"state_root={encode_state_root(state_root)} holders=- holder_classes=- detail={detail}"
    )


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
    hostname: str = HOST,
) -> DryRunChecks:
    if lines is None:
        lines = [parse_claim_line(_line_text(state_root=str(state_dir)))]  # type: ignore[list-item]
    return DryRunChecks(
        claim_lines=lambda _u: lines,
        naming=lambda _u: [] if naming is None else naming,
        lease_threads=lambda _r: set() if threads is None else threads,
        current_boot_id=lambda: current,
        boot_time=lambda: boot_time,
        hostname=lambda: hostname,
    )


def _dry(board: SpyBoard, state_dir: Path, checks: DryRunChecks) -> dict[str, Any]:
    return asyncio.run(
        dry_run(board, project=PROJECT, uuid=UUID, state_dir=state_dir, checks=checks)
    )


# --- the claim line ----------------------------------------------------------------------------


def test_parse_claim_line_v2_and_legacy(tmp_path: Path) -> None:
    root = str(tmp_path / "with space" / "state")
    new = parse_claim_line(_line_text(state_root=root, detail="a b=c boot_id=x state_root=/y"))
    assert new is not None and new.evidence
    assert (new.verdict, new.uuid, new.thread_id, new.host) == ("clear", UUID, THREAD, HOST)
    assert new.boot_id == BOOT_THEN
    assert new.state_root == root
    old = parse_claim_line(_line_text(boot_id=None))
    assert old is not None and not old.evidence
    assert old.boot_id is None and old.state_root is None and old.host is None
    assert parse_claim_line("INFO:other line") is None
    assert parse_claim_line(_line_text() + "\r\n") is not None
    warning = _line_text(verdict="duplicate").replace("INFO:", "WARNING:", 1)
    assert parse_claim_line(warning) is not None


def test_parse_claim_line_refuses_quotes_and_legacy_suffixes() -> None:
    """Gate round 1 Obj-2 (ruling msg-12153 item 2): a claim quoted inside another logger's
    message is no claim, and a legacy line whose free-text detail ends like the old suffix
    supplies no evidence field."""
    quoted = (
        "WARNING:spirrow_mindwire.conductor.core:decision log: malformed line: '"
        + _line_text()[len(PREFIX) :]
        + "'"
    )
    assert parse_claim_line(quoted) is None
    assert parse_claim_line("  " + _line_text()) is None
    other_logger = _line_text().replace("conductor.session_board:", "conductor.core:", 1)
    assert parse_claim_line(other_logger) is None
    legacy = parse_claim_line(
        _line_text(boot_id=None, detail=f"foo boot_id={BOOT_THEN} state_root=/data/state")
    )
    assert legacy is not None
    assert (legacy.boot_id, legacy.state_root, legacy.host, legacy.evidence) == (
        None,
        None,
        None,
        False,
    )
    # A legacy line cannot spell v=2 either: its first field is verdict=.
    fake_v2 = parse_claim_line(_line_text(boot_id=None, detail="v=2 host=host-a"))
    assert fake_v2 is not None and not fake_v2.evidence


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


def test_read_claim_lines_unlistable_dir_is_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate round 1 Obj-6 (ruling msg-12153 item 6): a directory that cannot be enumerated is
    unreadable logs, never "no claim line"."""
    logs = tmp_path / "logs"
    logs.mkdir()

    def denied(_path: Any) -> Any:
        raise PermissionError("denied")

    monkeypatch.setattr(os, "scandir", denied)
    assert read_claim_lines(logs, {UUID}) is None
    rep = asyncio.run(
        list_open(
            SpyBoard([_row()]),
            [PROJECT],
            claim_lines=lambda uuids: read_claim_lines(logs, uuids),
            load_record=lambda _u: None,
            here=HOST,
            alive=lambda _p, _c: False,
        )
    )
    assert rep["logs_readable"] is False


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
        # Gate round 1 Obj-1 (ruling msg-12153 item 1): only two Linux boot uuids compare.
        ("garbage", BOOT_NOW, RUN_ENDED_UNPROVEN),
        (BOOT_NOW, "garbage", RUN_ENDED_UNPROVEN),
        (BOOT_THEN[:8], BOOT_NOW, RUN_ENDED_UNPROVEN),  # truncated
        (BOOT_THEN, BOOT_NOW[:-1], RUN_ENDED_UNPROVEN),
        (BOOT_NOW.upper(), BOOT_NOW, RUN_ENDED_UNPROVEN),  # one boot, two spellings
        (BOOT_THEN.upper(), BOOT_NOW, RUN_ENDED_PROVEN),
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


def test_dry_run_states_the_hostname_premise(tmp_path: Path) -> None:
    """Takahito's ruling msg-12180: hostnames are assumed unique within the deployment, and
    every report says so, whether it passes or not."""
    assert "hostnames are assumed unique within the deployment" in HOST_PREMISE
    assert "SpirrowGames/spirrow-mindwire#700" in HOST_PREMISE
    for checks in (_checks(tmp_path), _checks(tmp_path, naming=[1])):
        assert _dry(SpyBoard([_row()]), tmp_path, checks)["host_premise"] == HOST_PREMISE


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


def test_claim_line_of_another_host_or_no_host_refuses(tmp_path: Path) -> None:
    """Gate round 1 Obj-3 (ruling msg-12153 item 3): logs of another host (copied, or a shared
    log dir) prove nothing here, and a line without a host does not either."""
    for host in ("host-b", None):
        line = parse_claim_line(_line_text(state_root=str(tmp_path), host=host))
        rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=[line]))  # type: ignore[list-item]
        assert {"row_open", "no_lease", "run_ended"} <= set(rep["failed"]), host
        assert rep["evidence"]["row_open"]["claim_host"] == host
        assert rep["evidence"]["row_open"]["this_host"] == HOST
        assert rep["would_close"] is False
    # The host check is against this host's name, not a constant.
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, hostname="host-b"))
    assert "row_open" in rep["failed"]


def test_logs_unreadable_or_no_line_or_two_lines_refuse(tmp_path: Path) -> None:
    one = parse_claim_line(_line_text(state_root=str(tmp_path)))
    assert one is not None
    refused = parse_claim_line(_line_text(verdict="duplicate", state_root=str(tmp_path)))
    assert refused is not None
    for lines in ([], [refused], [one, one]):
        rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=lines))
        assert {"row_open", "no_lease", "run_ended"} <= set(rep["failed"]), lines
    unreadable = dataclasses.replace(_checks(tmp_path), claim_lines=lambda _u: None)
    rep = _dry(SpyBoard([_row()]), tmp_path, unreadable)
    assert "row_open" in rep["failed"] and rep["would_close"] is False


def test_process_evidence_refusals(tmp_path: Path) -> None:
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, naming=[4242]))
    assert rep["failed"] == ["no_process"]
    assert rep["evidence"]["no_process"]["pids"] == [4242]
    unreadable = dataclasses.replace(_checks(tmp_path), naming=lambda _u: None)
    assert _dry(SpyBoard([_row()]), tmp_path, unreadable)["failed"] == ["no_process"]


def test_lease_evidence_refusals(tmp_path: Path) -> None:
    # The line names another state root than --state-dir.
    other = parse_claim_line(_line_text(state_root=str(tmp_path / "elsewhere")))
    assert other is not None
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=[other]))
    assert rep["failed"] == ["no_lease"]
    # A line written before v=2 is attribution only: no host, no state root, no boot id.
    old = parse_claim_line(_line_text(boot_id=None))
    assert old is not None
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=[old]))
    assert {"row_open", "no_lease", "run_ended"} == set(rep["failed"])
    # A v=2 line naming no state root.
    rootless = parse_claim_line(_line_text(state_root=None))
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=[rootless]))  # type: ignore[list-item]
    assert rep["failed"] == ["no_lease"]
    # A relative root (ruling msg-12153 item 5): its meaning depends on a cwd the line lacks.
    relative = parse_claim_line(_line_text(state_root=os.path.join("data", "state")))
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, lines=[relative]))  # type: ignore[list-item]
    assert rep["failed"] == ["no_lease"]
    assert rep["evidence"]["no_lease"]["detail"] == "the claim line's state root is not absolute"
    # The store is unreadable.
    unreadable = dataclasses.replace(_checks(tmp_path), lease_threads=lambda _r: None)
    assert _dry(SpyBoard([_row()]), tmp_path, unreadable)["failed"] == ["no_lease"]
    # A lease on the row's thread is held.
    rep = _dry(SpyBoard([_row()]), tmp_path, _checks(tmp_path, threads={THREAD}))
    assert rep["failed"] == ["no_lease"]


@pytest.mark.skipif(os.name == "nt", reason="Win32 paths collapse `..` lexically, as abspath does")
def test_state_root_symlink_then_parent_is_compared_resolved(tmp_path: Path) -> None:
    """Gate round 2 Obj-2 (ruling msg-12178 item 2): with ``srv/link -> mnt/run/subdir``, the
    root ``srv/link/../state`` is ``mnt/run/state`` on disk but ``srv/state`` to ``abspath``.
    The claim logs the resolved root, and the dry-run compares resolved dirs, so an empty store
    at the lexical ``srv/state`` cannot stand in for the run's store."""
    (tmp_path / "mnt" / "run" / "subdir").mkdir(parents=True)
    real_state = tmp_path / "mnt" / "run" / "state"
    lexical_state = tmp_path / "srv" / "state"
    real_state.mkdir()
    lexical_state.mkdir(parents=True)
    try:
        os.symlink(tmp_path / "mnt" / "run" / "subdir", tmp_path / "srv" / "link")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks cannot be made here")
    configured = os.path.join(str(tmp_path / "srv" / "link"), "..", "state")
    assert os.path.abspath(configured) == str(lexical_state)
    assert os.path.realpath(configured) == str(real_state)
    _store(real_state, {"version": 1, "repos": {"r": {"slots": {"0": _lease(THREAD)}}}})
    _store(lexical_state, {"version": 1, "repos": {}})
    assert lease_threads_at(real_state) == {THREAD}
    assert lease_threads_at(lexical_state) == set()

    # The claim side: the line names the resolved root.
    assert session_board_module.resolve_existing_dir(configured) == str(real_state)

    line = parse_claim_line(_line_text(state_root=str(real_state)))
    assert line is not None
    real_checks = dataclasses.replace(
        _checks(tmp_path, lines=[line]), lease_threads=lease_threads_at
    )
    # --state-dir given lexically: it resolves to another dir, so no_lease fails.
    rep = _dry(SpyBoard([_row()]), lexical_state, real_checks)
    assert rep["failed"] == ["no_lease"]
    assert rep["evidence"]["no_lease"]["detail"] == "--state-dir is not the run's state root"
    # --state-dir given as configured: same resolved dir, and the held lease is seen.
    rep = _dry(SpyBoard([_row()]), Path(configured), real_checks)
    assert rep["failed"] == ["no_lease"]
    assert rep["evidence"]["no_lease"]["detail"] == f"a lease on thread {THREAD} is held"


def test_lease_store_read_from_the_lines_state_root(tmp_path: Path) -> None:
    seen: list[Path] = []
    checks = dataclasses.replace(
        _checks(tmp_path),
        lease_threads=lambda r: seen.append(r) or set(),  # type: ignore[func-returns-value]
    )
    _dry(SpyBoard([_row()]), tmp_path, checks)
    # The directory compared is the one read (ruling msg-12192 item 1b).
    assert seen == [Path(os.path.realpath(tmp_path, strict=True))]


@pytest.mark.skipif(os.name == "nt", reason="Win32 collapses `..` before it opens the path")
def test_state_dir_through_a_missing_component_is_not_resolved(tmp_path: Path) -> None:
    """Gate round 3 Obj-1 (ruling msg-12192 item 1c): ``<tmp>/missing/../state`` with
    ``missing`` absent is ``<tmp>/state`` to non-strict ``realpath``, but the kernel cannot walk
    it. Even with a valid empty store at the logged root, ``no_lease`` fails closed."""
    state = tmp_path / "state"
    state.mkdir()
    _store(state, {"version": 1, "repos": {}})
    assert lease_threads_at(state) == set()
    via_missing = Path(os.path.join(str(tmp_path), "missing", "..", "state"))
    assert not (tmp_path / "missing").exists()
    line = parse_claim_line(_line_text(state_root=str(state)))
    assert line is not None
    checks = dataclasses.replace(_checks(state, lines=[line]), lease_threads=lease_threads_at)
    rep = _dry(SpyBoard([_row()]), via_missing, checks)
    assert rep["failed"] == ["no_lease"]
    assert rep["evidence"]["no_lease"]["detail"] == (
        "the state root or --state-dir could not be resolved"
    )
    assert rep["would_close"] is False


@pytest.mark.skipif(os.name == "nt", reason="Win32 collapses `..` before it opens the path")
def test_state_dir_through_a_regular_file_is_not_resolved(tmp_path: Path) -> None:
    """Gate round 4 Obj-1 (ruling msg-12217 item b): ``<tmp>/file/../state`` with ``file`` a
    regular file. CPython 3.11/3.12 strict ``realpath`` gives ``<tmp>/state``, but the kernel's
    walk fails with ENOTDIR. Even with a valid empty store at the logged root, ``no_lease``
    fails closed."""
    state = tmp_path / "state"
    state.mkdir()
    _store(state, {"version": 1, "repos": {}})
    (tmp_path / "file").write_text("x", encoding="utf-8")
    via_file = Path(os.path.join(str(tmp_path), "file", "..", "state"))
    assert session_board_module.resolve_existing_dir(via_file) is None
    line = parse_claim_line(_line_text(state_root=str(state)))
    assert line is not None
    checks = dataclasses.replace(_checks(state, lines=[line]), lease_threads=lease_threads_at)
    rep = _dry(SpyBoard([_row()]), via_file, checks)
    assert rep["failed"] == ["no_lease"]
    assert rep["evidence"]["no_lease"]["detail"] == (
        "the state root or --state-dir could not be resolved"
    )
    assert rep["would_close"] is False


def test_resolver_is_not_believed_over_the_kernel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Ruling msg-12217 item (b), the class test, on every platform: when ``realpath`` names
    another existing directory than the kernel walks for the same spelling, the helper gives
    ``None`` and ``no_lease`` fails closed, whatever the spelling that caused it."""
    state = tmp_path / "state"
    decoy = tmp_path / "decoy"
    state.mkdir()
    decoy.mkdir()
    _store(state, {"version": 1, "repos": {}})
    _store(decoy, {"version": 1, "repos": {}})
    line = parse_claim_line(_line_text(state_root=str(state)))
    assert line is not None
    checks = dataclasses.replace(_checks(state, lines=[line]), lease_threads=lease_threads_at)
    # Unpatched, the same inputs pass no_lease: the patch alone is what fails it below.
    assert "no_lease" not in _dry(SpyBoard([_row()]), state, checks)["failed"]

    real = os.path.realpath

    def lying(p: Any, *args: Any, **kwargs: Any) -> str:
        return str(decoy) if os.fspath(p) == str(state) else real(p, *args, **kwargs)

    monkeypatch.setattr(os.path, "realpath", lying)
    assert session_board_module.resolve_existing_dir(state) is None
    rep = _dry(SpyBoard([_row()]), state, checks)
    assert rep["failed"] == ["no_lease"]
    assert rep["evidence"]["no_lease"]["detail"] == (
        "the state root or --state-dir could not be resolved"
    )
    assert rep["would_close"] is False


def _two_cased_dirs(parent: Path) -> tuple[Path, Path]:
    """``State`` with a valid empty store and ``state`` with a lease on the thread held: two
    directories whose names differ only in case (ruling msg-12226 item b)."""
    upper, lower = parent / "State", parent / "state"
    upper.mkdir()
    try:
        lower.mkdir()
    except FileExistsError:
        pytest.skip("this filesystem cannot hold State and state side by side")
    if os.path.samefile(upper, lower):
        pytest.skip("this filesystem folds case")
    _store(upper, {"version": 1, "repos": {}})
    _store(lower, {"version": 1, "repos": {"r": {"slots": {"0": _lease(THREAD)}}}})
    return upper, lower


def _assert_other_dir_refused(upper: Path, lower: Path) -> None:
    assert not os.path.samefile(upper, lower)
    line = parse_claim_line(_line_text(state_root=str(upper)))
    assert line is not None
    checks = dataclasses.replace(_checks(lower, lines=[line]), lease_threads=lease_threads_at)
    rep = _dry(SpyBoard([_row()]), lower, checks)
    assert rep["failed"] == ["no_lease"]
    assert rep["evidence"]["no_lease"]["detail"] == "--state-dir is not the run's state root"
    assert rep["would_close"] is False


def test_case_folded_names_of_two_directories_are_not_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate round 5 of #696 (msg-12224), portable: ``normcase`` folding case as it does on
    Windows must not make two distinct directories compare equal."""
    upper, lower = _two_cased_dirs(tmp_path)
    monkeypatch.setattr(os.path, "normcase", str.lower)
    _assert_other_dir_refused(upper, lower)


@pytest.mark.skipif(os.name != "nt", reason="per-directory case sensitivity is a Windows feature")
def test_case_sensitive_windows_directory_pair_is_not_one(tmp_path: Path) -> None:
    """The same case on a Windows directory made case-sensitive (msg-12226 item b)."""
    import subprocess

    parent = tmp_path / "cs"
    parent.mkdir()
    try:
        done = subprocess.run(
            ["fsutil", "file", "setCaseSensitiveInfo", str(parent), "enable"],
            capture_output=True,
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        pytest.skip("fsutil could not be run")
    if done.returncode != 0:
        pytest.skip("fsutil could not make the directory case-sensitive")
    upper, lower = _two_cased_dirs(parent)
    _assert_other_dir_refused(upper, lower)


def test_one_directory_spelled_in_another_case_passes_where_it_resolves_identically(
    tmp_path: Path,
) -> None:
    """Dropping case folding does not refuse one directory spelled in another case, on a
    filesystem that folds case, provided both spellings resolve to an identical string (msg-12226
    item b). That is the whole positive guarantee (gate round 6 of #696, msg-12236 fix_cut;
    ruling msg-12238): where ``realpath`` does not canonicalize case, the spellings resolve to
    different strings and the refusal is pinned by
    :func:`test_one_directory_resolved_to_two_spellings_is_refused`."""
    state = tmp_path / "ci_Dir"
    state.mkdir()
    other = tmp_path / "CI_DIR"
    if not other.exists() or not os.path.samefile(state, other):
        pytest.skip("this filesystem is case-sensitive")
    resolved_state = session_board_module.resolve_existing_dir(state)
    resolved_other = session_board_module.resolve_existing_dir(other)
    assert resolved_state is not None and resolved_other is not None
    if resolved_state != resolved_other:
        pytest.skip("realpath here does not canonicalize case; the refusal is tested separately")
    _store(state, {"version": 1, "repos": {}})
    line = parse_claim_line(_line_text(state_root=resolved_state))
    assert line is not None
    checks = dataclasses.replace(_checks(other, lines=[line]), lease_threads=lease_threads_at)
    rep = _dry(SpyBoard([_row()]), other, checks)
    assert "no_lease" not in rep["failed"]
    assert rep["evidence"]["no_lease"]["detail"] == "no lease on the thread"


def test_one_directory_resolved_to_two_spellings_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Gate round 6 of #696 (msg-12236 fix_cut, ruling msg-12238), portable: when the resolver
    returns two different strings for one directory (as POSIX ``realpath`` can on a
    case-insensitive, case-preserving filesystem), the comparison does not reach ``samestat``
    and ``no_lease`` fails closed, showing both resolved spellings. A trailing separator stands
    in for the second spelling: it names the same directory to the kernel but is another
    string."""
    state = tmp_path / "state"
    state.mkdir()
    _store(state, {"version": 1, "repos": {}})
    claimed = session_board_module.resolve_existing_dir(state)
    assert claimed is not None
    variant = claimed + os.sep
    assert os.path.samefile(claimed, variant) and variant != claimed
    given = tmp_path / "given"
    given.mkdir()

    def resolver(path: str | os.PathLike[str] | None) -> str | None:
        if path is not None and os.fspath(path) == os.fspath(given):
            return variant
        return session_board_module.resolve_existing_dir(path)

    monkeypatch.setattr(
        "spirrow_mindwire.session_board_without_record.resolve_existing_dir", resolver
    )
    # The claim logs the resolver's spelling; the dry-run sees another spelling of that dir.
    line = parse_claim_line(_line_text(state_root=claimed))
    assert line is not None
    checks = dataclasses.replace(_checks(given, lines=[line]), lease_threads=lease_threads_at)
    rep = _dry(SpyBoard([_row()]), given, checks)
    assert rep["failed"] == ["no_lease"]
    no_lease = rep["evidence"]["no_lease"]
    assert no_lease["holds"] is False
    assert no_lease["detail"] == "--state-dir is not the run's state root"
    assert no_lease["resolved_state_root"] == claimed
    assert no_lease["resolved_state_dir"] == variant
    assert rep["would_close"] is False


def test_current_boot_id_reader_raising_is_unproven(tmp_path: Path) -> None:
    def boom() -> str:
        raise OSError("no")

    checks = dataclasses.replace(_checks(tmp_path), current_boot_id=boom)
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


# --- the real lease adapter (ruling msg-12153 item 8) -----------------------------------------


def _lease(thread: str, slot: str = "0") -> dict[str, Any]:
    return {
        "slot": slot,
        "thread_id": thread,
        "turn_id": "turn-1",
        "acquired_at": "2026-12-14T00:00:00Z",
        "state": "running",
    }


def _store(root: Path, content: Any) -> None:
    text = content if isinstance(content, str) else json.dumps(content)
    (root / "slot-leases.json").write_text(text, encoding="utf-8")


def test_lease_threads_at_real_store(tmp_path: Path) -> None:
    from spirrow_mindwire.clone_slot_lease import LeaseStore

    # Absent file: not "no lease", but unknown.
    assert lease_threads_at(tmp_path) is None
    assert lease_threads_at(tmp_path / "missing") is None
    # An empty, valid store.
    _store(tmp_path, {"version": 1, "repos": {}})
    assert lease_threads_at(tmp_path) == set()
    # Populated; a free slot (no ``state``) is not a lease.
    _store(
        tmp_path,
        {
            "version": 1,
            "repos": {
                "r": {"slots": {"0": _lease(THREAD), "1": {"last_thread_id": "T-free"}}},
                "s": {"slots": {"0": _lease("T-y")}, "waiting": {}},
            },
        },
    )
    assert lease_threads_at(tmp_path) == {THREAD, "T-y"}
    # The same file as the production store reads it: same threads.
    assert {lease.thread_id for lease in LeaseStore(tmp_path).all_leases()} == {THREAD, "T-y"}


@pytest.mark.parametrize(
    "content",
    [
        "{not json",
        "[]",
        {"version": 2, "repos": {}},
        {"version": True, "repos": {}},  # True == 1 in Python (gate round 2 Obj-3)
        {"version": 1.0, "repos": {}},
        {"version": "1", "repos": {}},
        {"repos": {}},
        {"version": 1, "repos": []},
        {"version": 1},
        {"version": 1, "repos": {"r": []}},
        {"version": 1, "repos": {"r": {"slots": []}}},
        {"version": 1, "repos": {"r": {"slots": {"0": "running"}}}},
        {"version": 1, "repos": {"r": {"slots": {"0": {"state": "running"}}}}},  # no thread
        {"version": 1, "repos": {"r": {"slots": {"0": {**_lease(THREAD), "state": "bogus"}}}}},
    ],
    ids=[
        "unreadable-json",
        "not-object",
        "wrong-version",
        "bool-version",
        "float-version",
        "string-version",
        "no-version",
        "repos-not-object",
        "no-repos",
        "repo-not-object",
        "slots-not-object",
        "slot-not-object",
        "lease-missing-field",
        "lease-bad-state",
    ],
)
def test_lease_threads_at_malformed_fails_closed(tmp_path: Path, content: Any) -> None:
    _store(tmp_path, content)
    assert lease_threads_at(tmp_path) is None


def test_lease_threads_at_unreadable_file_fails_closed(tmp_path: Path) -> None:
    (tmp_path / "slot-leases.json").mkdir()  # exists, but reading it raises
    assert lease_threads_at(tmp_path) is None


def test_lease_threads_at_writes_nothing(tmp_path: Path) -> None:
    """No lock file, no mkdir, no write-back, whatever the store holds."""

    def snapshot(root: Path) -> dict[str, tuple[int, int]]:
        return {
            str(p.relative_to(root)): (p.stat().st_mtime_ns, p.stat().st_size)
            for p in root.rglob("*")
        }

    empty = tmp_path / "empty"
    empty.mkdir()
    lease_threads_at(empty)
    assert snapshot(empty) == {}
    lease_threads_at(tmp_path / "absent")
    assert not (tmp_path / "absent").exists()
    full = tmp_path / "full"
    full.mkdir()
    _store(full, {"version": 1, "repos": {"r": {"slots": {"0": _lease(THREAD)}}}})
    before = snapshot(full)
    assert lease_threads_at(full) == {THREAD}
    assert snapshot(full) == before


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


@pytest.mark.parametrize(
    ("verdicts", "attributed"),
    [
        (["duplicate"], False),
        (["undeclared"], False),
        (["undeclared", "duplicate"], False),
        (["undeclared", "clear"], True),
        (["clear", "duplicate"], True),  # the attributing line is the clear one
    ],
)
def test_list_open_attributes_only_clear_lines(verdicts: list[str], attributed: bool) -> None:
    """Gate round 1 Obj-4 (ruling msg-12153 item 4): a failed claim is not a local claim."""
    lines = [parse_claim_line(_line_text(verdict=v)) for v in verdicts]
    rep = asyncio.run(
        list_open(
            SpyBoard([_row()]),
            [PROJECT],
            claim_lines=lambda _u: {UUID: lines},  # type: ignore[dict-item]
            load_record=lambda _u: None,
            here=HOST,
            alive=lambda _p, _c: False,
        )
    )
    assert bool(rep["rows"]) is attributed and bool(rep["unattributed"]) is not attributed
    if attributed:
        assert rep["rows"][0]["claim_line"]["verdict"] == "clear"


def test_list_open_ignores_a_v2_line_of_another_host() -> None:
    """Ruling msg-12153 item 3: a v=2 line attributes only when its host is this host; a legacy
    line names no host and still attributes (item 2c)."""
    board = SpyBoard([_row(cc_session_uuid="a"), _row(cc_session_uuid="b")])
    lines = {
        "a": [parse_claim_line(_line_text(uuid="a", host="host-b"))],
        "b": [parse_claim_line(_line_text(uuid="b", boot_id=None))],
    }
    rep = asyncio.run(
        list_open(
            board,
            [PROJECT],
            claim_lines=lambda _u: lines,  # type: ignore[arg-type,return-value]
            load_record=lambda _u: None,
            here=HOST,
            alive=lambda _p, _c: False,
        )
    )
    assert [r["uuid"] for r in rep["rows"]] == ["b"]
    assert [r["uuid"] for r in rep["unattributed"]] == ["a"]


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


class _DeclareSpy:
    """A board on which every claim clears; records each ``session_declare`` uuid."""

    def __init__(self) -> None:
        self.declared: list[str] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == TOOL_DECLARE:
            if arguments.get("kind") == "start":
                self.declared.append(str(arguments["cc_session_uuid"]))
            return {"status": "declared"}
        return {
            "status": "listed",
            "items": [_row(cc_session_uuid=self.declared[-1], thread_id="T-1")],
        }


def test_claim_uuid_is_fresh_per_claim_with_the_production_default(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Ruling msg-12153 item 9a: two claims through a board built with the production default
    uuid factory declare two distinct uuids, and the uuid each claim returns is the one it
    declared."""
    caplog.set_level(logging.INFO)
    spy = _DeclareSpy()
    board = SessionBoard(spy, project=PROJECT)
    first = asyncio.run(board.claim("T-1", IDENTITY))
    second = asyncio.run(board.claim("T-1", IDENTITY))
    assert first.may_spawn and second.may_spawn
    assert len(spy.declared) == 2 and spy.declared[0] != spy.declared[1]
    assert [first.cc_session_uuid, second.cc_session_uuid] == spy.declared


#: Anything in a string literal or keyword that resumes or continues a CLI / SDK session by id.
_RESUME = re.compile(
    r"""["'][^"'\n]*--(resume|continue)(?![\w-])|\bresume\s*=|\bcontinue_conversation\b"""
)


@pytest.mark.parametrize(
    ("text", "hit"),
    [
        ('args = ["--resume", u]', True),
        ('f"--resume={u}"', True),
        ("'claude --continue'", True),
        ("ClaudeAgentOptions(resume=u)", True),
        ("opts.continue_conversation", True),
        ('"--resumed-at"', False),
        ('"--resume-notice-summons"', False),  # loop_runner's own flag, not a session resume
        ("resumed = True", False),
    ],
)
def test_resume_guard_pattern(text: str, hit: bool) -> None:
    assert bool(_RESUME.search(text)) is hit


def test_nothing_resumes_a_session_by_uuid() -> None:
    """Ruling msg-12153 item 9b: no source file names a resume / continue argument or option,
    so once the claiming run is gone no process can come back under the same uuid. If this
    changes, the dry-run's evidence has to be revisited (v2 Obj-1-2)."""
    root = Path(spirrow_mindwire.__file__).parent
    hits = [
        str(p.relative_to(root))
        for p in root.rglob("*.py")
        if _RESUME.search(p.read_text(encoding="utf-8"))
    ]
    assert hits == []


@pytest.mark.parametrize("role", ["proposer", "implementer", "naysayer"])
def test_role_turn_sdk_options_never_resume(role: str, tmp_path: Path) -> None:
    """Ruling msg-12153 item 9c: the options production builds for each role turn start a new
    session — ``resume`` is None and ``continue_conversation`` is False."""
    from test_role_tool_surface import _role_options

    options = _role_options(role, tmp_path)
    assert options.resume is None
    assert options.continue_conversation is False


def test_watcher_session_sdk_options_never_resume(tmp_path: Path) -> None:
    """Ruling msg-12153 item 9c, for ``claude_code/session.py``'s ``invoke_claude_code``."""
    from claude_agent_sdk import ResultMessage

    from spirrow_mindwire.claude_code import invoke_claude_code

    seen: list[Any] = []

    async def runner(*, prompt: str, options: Any) -> Any:
        seen.append(options)
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="s",
        )

    asyncio.run(invoke_claude_code("hi", cwd=tmp_path, system_prompt="s", runner=runner))
    assert len(seen) == 1
    assert seen[0].resume is None and seen[0].continue_conversation is False
