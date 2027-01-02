"""PR-A0 A0b (T-adr23-unit5-parallel-dispatch-configurable-n, Bohr v13 msg-15422 §2-§3, v14
msg-15424 Obj-13-2/13-3): the shared append-only logs and the tierc annotation compaction
under the side-file lock.

The cross-process case runs real child processes, so the Windows (``msvcrt.locking``) and POSIX
(``fcntl.flock``) paths are each exercised on the platform the suite runs on.
"""

from __future__ import annotations

import json
import logging
import subprocess
import sys
import textwrap
from collections.abc import Callable
from pathlib import Path

import pytest

from spirrow_mindwire.decider import annotation as ann
from spirrow_mindwire.filesystem import file_lock
from spirrow_mindwire.filesystem.file_lock import lock_path_for
from spirrow_mindwire.stall_ledger.lock import LedgerLock

_ROUNDS = 60

_APPENDER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from spirrow_mindwire.filesystem.file_lock import held_lock

    path, tag, rounds = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
    for i in range(rounds):
        with held_lock(path, 30.0), path.open("a", encoding="utf-8", newline="\\n") as fh:
            fh.write('{"tag": "%s", "i": %d, "pad": "%s"}\\n' % (tag, i, "x" * 2000))
    """
)


def test_two_processes_appending_keep_every_line_whole(tmp_path: Path) -> None:
    path = tmp_path / "shared.jsonl"
    procs = [
        subprocess.Popen([sys.executable, "-c", _APPENDER, str(path), tag, str(_ROUNDS)])
        for tag in ("a", "b")
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    rows = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 2 * _ROUNDS
    for tag in ("a", "b"):
        assert sorted(r["i"] for r in rows if r["tag"] == tag) == list(range(_ROUNDS))


@pytest.fixture
def held() -> Callable[[Path], LedgerLock]:
    """Hold the side lock of ``path`` from this process via a second handle; cap waits short."""

    def _hold(path: Path) -> LedgerLock:
        lock = LedgerLock(lock_path_for(path))
        assert lock.acquire({"pid": 0})
        return lock

    return _hold


def test_continuation_ledger_timeout_writes_nothing_and_raises(
    tmp_path: Path,
    held: Callable[[Path], LedgerLock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Propagating writer: no row, and the failure reaches the caller."""
    from spirrow_mindwire.conductor import continuation_ledger as ledger

    monkeypatch.setattr(ledger, "APPEND_LOCK_WAIT_S", 0.05)
    path = tmp_path / "continuation_ledger.jsonl"
    row = {"kind": "continue_admitted", "project": "p", "thread": "T-x", "relay_msg_id": "msg-1"}
    lock = held(path)
    try:
        with pytest.raises(OSError):
            ledger._append_once(path, row)
    finally:
        lock.release()
    assert not path.exists()
    assert ledger._append_once(path, row) is True  # the lock released, the row now lands once


def test_send_log_timeout_warns_and_continues(
    tmp_path: Path,
    held: Callable[[Path], LedgerLock],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """WARNING writer: no row, a logged error, and the caller continues."""
    from spirrow_mindwire.magickit import gateway
    from spirrow_mindwire.value_objects import ThreadRef

    monkeypatch.setattr(gateway, "APPEND_LOCK_WAIT_S", 0.05)
    path = tmp_path / "tier_c_send_log.jsonl"
    gw = gateway.MagickitChatroomGateway(None, tier_c_send_log=path)  # type: ignore[arg-type]
    lock = held(path)
    try:
        with caplog.at_level(logging.ERROR):
            gw._record_tier_c_send(ThreadRef("p", "T-x", "u"), "msg-1", "ok", None)
    finally:
        lock.release()
    assert not path.exists()
    assert "tier_c send record not written" in caplog.text


def test_compaction_timeout_keeps_existing_lines(
    tmp_path: Path,
    held: Callable[[Path], LedgerLock],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Compaction: no replace while another holder has the lock; every line stays."""
    monkeypatch.setattr(ann, "APPEND_LOCK_WAIT_S", 0.05)
    path = tmp_path / "tierc_annotations.jsonl"
    path.write_text("".join(f'{{"n": {i}}}\n' for i in range(10)), encoding="utf-8")
    before = path.read_bytes()
    lock = held(path)
    try:
        with pytest.raises(file_lock.FileLockTimeoutError):
            ann.compact_annotations(path, keep_lines=2)
    finally:
        lock.release()
    assert path.read_bytes() == before


def test_append_over_the_limit_compacts_without_reentering_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An append that crosses ``COMPACT_AT_BYTES`` compacts in the same call (Obj-13-3): the
    append releases the lock first, so the compaction can take it and nothing hangs."""
    monkeypatch.setattr(ann, "APPEND_LOCK_WAIT_S", 2.0)
    monkeypatch.setattr(ann, "COMPACT_AT_BYTES", 10)
    monkeypatch.setattr(ann, "KEEP_LINES", 1)
    path = tmp_path / "tierc_annotations.jsonl"
    path.write_text('{"old": 1}\n{"old": 2}\n', encoding="utf-8")
    monkeypatch.setattr(ann, "asdict", lambda _a: {"new": 3})
    ann.append_annotation(path, object())  # type: ignore[arg-type]
    assert path.read_text(encoding="utf-8").splitlines() == ['{"new": 3}']


_SAME_KEY_APPENDER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from spirrow_mindwire.conductor import continuation_ledger as ledger

    ledger.APPEND_LOCK_WAIT_S = 30.0
    path, keys = Path(sys.argv[1]), int(sys.argv[2])
    for i in range(keys):
        ledger._append_once(
            path,
            {"kind": "continue_admitted", "project": "p", "thread": "T-x",
             "relay_msg_id": "msg-%d" % i},
        )
    """
)


def test_continuation_ledger_same_key_race_writes_each_row_once(tmp_path: Path) -> None:
    """Obj-15-1: two processes append the SAME keys at once; each key lands exactly once.

    Different rows per process would not catch the duplicate check moving outside the lock."""
    from spirrow_mindwire.conductor import continuation_ledger as ledger

    path = tmp_path / "continuation_ledger.jsonl"
    keys = 30
    procs = [
        subprocess.Popen([sys.executable, "-c", _SAME_KEY_APPENDER, str(path), str(keys)])
        for _ in range(2)
    ]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    rows = ledger.read_ledger(path).rows
    assert sorted(r["relay_msg_id"] for r in rows) == sorted(f"msg-{i}" for i in range(keys))
