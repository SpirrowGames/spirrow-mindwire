"""PR-A0 (T-adr23-unit5-parallel-dispatch-configurable-n, Bohr v11-v14): the side-file lock that
closes the shared ``load -> modify -> save`` window once several conductors run at once.

The cross-process cases run real child processes, so the Windows (``msvcrt.locking``) and POSIX
(``fcntl.flock``) paths are each exercised on the platform the suite runs on.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from spirrow_mindwire.executor_pool.state import ExecutorStateStore, ThreadExecState
from spirrow_mindwire.filesystem.file_lock import FileLockTimeoutError, held_lock, lock_path_for
from spirrow_mindwire.stall_ledger.lock import LedgerLock

_ROUNDS = 40

_WORKER = textwrap.dedent(
    """
    import sys
    from pathlib import Path
    from spirrow_mindwire.executor_pool.state import ExecutorStateStore, ThreadExecState

    state_dir, thread_id, rounds = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3])
    store = ExecutorStateStore(state_dir, lock_wait_s=30.0)
    for i in range(rounds):
        with store.locked():
            threads = dict(store.load())
            threads[thread_id] = ThreadExecState(no_match_since=float(i + 1))
            store.save(threads)
    """
)


def _run(*args: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen([sys.executable, "-c", *args])


def test_two_processes_keep_both_updates(tmp_path: Path) -> None:
    """Two conductors updating different threads of one state file: neither update is lost."""
    procs = [_run(_WORKER, str(tmp_path), tid, str(_ROUNDS)) for tid in ("T-a", "T-b")]
    assert [p.wait(timeout=120) for p in procs] == [0, 0]
    threads = ExecutorStateStore(tmp_path).load()
    assert threads["T-a"].no_match_since == float(_ROUNDS)
    assert threads["T-b"].no_match_since == float(_ROUNDS)


def test_executor_state_lock_timeout_saves_nothing(tmp_path: Path) -> None:
    """Lock held elsewhere past the wait: an OSError is raised and the file is not written."""
    store = ExecutorStateStore(tmp_path, lock_wait_s=0.05)
    holder = LedgerLock(lock_path_for(store.path))
    assert holder.acquire({"pid": 0})
    try:
        with pytest.raises(FileLockTimeoutError) as excinfo, store.locked():
            store.save({"T-a": ThreadExecState(no_match_since=1.0)})
        assert isinstance(excinfo.value, OSError)
    finally:
        holder.release()
    assert not store.path.exists()


def test_lock_of_a_dead_holder_is_taken(tmp_path: Path) -> None:
    """A holder that dies without releasing: the OS drops the lock and the next taker gets it."""
    path = tmp_path / "shared.json"
    code = textwrap.dedent(
        """
        import os, sys
        from pathlib import Path
        from spirrow_mindwire.filesystem.file_lock import lock_path_for
        from spirrow_mindwire.stall_ledger.lock import LedgerLock
        assert LedgerLock(lock_path_for(Path(sys.argv[1]))).acquire({"pid": os.getpid()})
        os._exit(0)
        """
    )
    assert _run(code, str(path)).wait(timeout=60) == 0
    with held_lock(path, 5.0):
        pass
    assert lock_path_for(path).exists()


def test_uncontended_save_is_byte_identical(tmp_path: Path) -> None:
    """N=1 (INV-0): with no other holder, a locked load/save writes what an unlocked save wrote."""
    threads = {"T-a": ThreadExecState(stranded_on="sg-01", last_executor="local")}
    plain = ExecutorStateStore(tmp_path / "plain")
    plain.save(threads)
    locked = ExecutorStateStore(tmp_path / "locked")
    with locked.locked():
        assert locked.load() == {}
        locked.save(threads)
    assert locked.path.read_bytes() == plain.path.read_bytes()
    assert json.loads(locked.path.read_text(encoding="utf-8"))["version"] == 1
