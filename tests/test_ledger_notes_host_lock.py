"""PR-A0 (T-adr23-unit5-parallel-dispatch-configurable-n, Bohr msg-15564 / msg-15566, Einstein
Obj-16-3 / Obj-16-4): ``LedgerNotes.append_note`` holds a per-(project, task) file lock from
before the Magickit read until after the Magickit write, so two processes on one host cannot both
read the same notes and overwrite each other.

The cross-process case runs real child processes against one fake Magickit whose notes live in a
file both children read and write, so a lock that covered only the write would lose a row.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.magickit.ledger_notes import (
    LedgerError,
    LedgerFailure,
    LedgerHead,
    LedgerJournal,
    LedgerNotes,
    TaskLocks,
)
from spirrow_mindwire.stall_ledger.lock import LedgerLock

_PROJECT = "proj"
_TASK = "T42"
_ROUNDS = 5

_CHILD = textwrap.dedent(
    """
    import asyncio, json, os, sys, time
    from pathlib import Path
    from spirrow_mindwire.magickit.ledger_notes import LedgerJournal, LedgerNotes, TaskLocks

    store, trace, root, tag, rounds = (
        Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], int(sys.argv[5])
    )

    def mark(kind):
        with trace.open("a", encoding="utf-8", newline="\\n") as fh:
            fh.write(json.dumps({"tag": tag, "kind": kind}) + "\\n")

    class FileMagickit:
        async def call_tool(self, name, arguments):
            if name == "get_task":
                mark("read")
                notes = store.read_text(encoding="utf-8")
                await asyncio.sleep(0.05)  # widen the read-to-write window
                return {"success": True, "task": {"task_id": arguments["task_id"],
                        "notes": notes}, "phase": "Phase 2", "project": arguments["project"]}
            if name == "update_task":
                store.write_text(arguments["description"], encoding="utf-8")
                mark("write")
                return {"success": True}
            raise AssertionError(name)

    async def sink(_event):
        return None

    async def main():
        notes = LedgerNotes(mcp=FileMagickit(), project_id="proj", thread_id="T-x",
                            on_event=sink, journal=LedgerJournal(root), locks=TaskLocks(),
                            lock_wait_s=60.0)
        for i in range(rounds):
            await notes.append_note("T42", f"{tag}-{i}")

    asyncio.run(main())
    """
)


def test_two_processes_appending_to_one_task_keep_both(tmp_path: Path) -> None:
    store = tmp_path / "notes.txt"
    store.write_text("base", encoding="utf-8")
    trace = tmp_path / "trace.jsonl"
    root = tmp_path / "ledger"
    procs = [
        subprocess.Popen(
            [sys.executable, "-c", _CHILD, str(store), str(trace), str(root), tag, str(_ROUNDS)]
        )
        for tag in ("a", "b")
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    final = store.read_text(encoding="utf-8")
    for tag in ("a", "b"):
        for i in range(_ROUNDS):
            assert f"{tag}-{i}" in final
    # Exclusive from read to write: every read is followed by the same child's write before any
    # other child reads (a lock around the write alone would interleave the reads).
    marks = [json.loads(line) for line in trace.read_text(encoding="utf-8").splitlines()]
    assert len(marks) == 4 * _ROUNDS
    for read, write in zip(marks[0::2], marks[1::2], strict=True):
        assert (read["kind"], write["kind"]) == ("read", "write")
        assert read["tag"] == write["tag"]


class _Magickit:
    def __init__(self) -> None:
        self.calls: list[str] = []
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append(name)
        if name == "get_task":
            self.entered.set()
            await self.release.wait()
            return {"success": True, "task": {"notes": ""}, "phase": "Phase 2"}
        return {"success": True}


def _notes(mcp: Any, root: Path, *, lock_wait_s: float = 2.0) -> LedgerNotes:
    async def sink(_event: Any) -> None:
        return None

    return LedgerNotes(
        mcp=mcp,
        project_id=_PROJECT,
        thread_id="T-x",
        on_event=sink,
        journal=LedgerJournal(root),
        head=LedgerHead(msg_id="msg-1"),
        locks=TaskLocks(),
        now=lambda: datetime(2026, 12, 31, tzinfo=UTC),
        lock_wait_s=lock_wait_s,
    )


@pytest.mark.anyio
async def test_a_lock_wait_past_the_limit_writes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "ledger"
    other = LedgerLock(root / _PROJECT / f"{_TASK}.lock")
    assert other.acquire({"pid": 0})
    mcp = _Magickit()
    try:
        with pytest.raises(LedgerError) as err:
            await _notes(mcp, root, lock_wait_s=0.05).append_note(_TASK, "text")
    finally:
        other.release()
    assert err.value.reason is LedgerFailure.UNEXPECTED_ERROR
    assert mcp.calls == []
    assert not (root / _PROJECT / _TASK).exists()


@pytest.mark.anyio
async def test_a_cancelled_append_releases_the_lock(tmp_path: Path) -> None:
    root = tmp_path / "ledger"
    mcp = _Magickit()
    task = asyncio.ensure_future(_notes(mcp, root).append_note(_TASK, "text"))
    await asyncio.wait_for(mcp.entered.wait(), timeout=10)
    probe = LedgerLock(root / _PROJECT / f"{_TASK}.lock")
    assert not probe.acquire({"pid": 0})  # held while the read is in flight
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert probe.acquire({"pid": 0})
    probe.release()
