"""PR #761 gate round 1, objection 4: one writer at a time (dispatch, recovery, sweep)."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import threading
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.executor_pool.inflight_lock import (
    InflightLockTimeoutError,
    inflight_lock,
)
from spirrow_mindwire.executor_pool.recover_rows import recover_completed
from spirrow_mindwire.executor_pool.recover_verdict import CONDUCTOR_INFLIGHT_FILENAME
from spirrow_mindwire.executor_pool.remote import RequestRow
from spirrow_mindwire.executor_pool.remote_dispatch import record_dispatch
from spirrow_mindwire.executor_pool.remote_dispatch_ledger import (
    RemoteDispatch,
    RemoteDispatchLedger,
)

REPO = Path(__file__).resolve().parent.parent
EXECUTOR = "sg-proof-dev-01"


def _hook(state: Path, n: int) -> Any:
    return record_dispatch(
        state, run_id=f"run-{n}", project="p", thread_id=f"T-{n}", executor=EXECUTOR
    )


def _inflight(state: Path) -> dict[str, Any]:
    return json.loads((state / CONDUCTOR_INFLIGHT_FILENAME).read_text(encoding="utf-8"))  # type: ignore[no-any-return]


def test_held_lock_blocks_dispatch_and_writes_nothing(tmp_path: Path, monkeypatch: Any) -> None:
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text("{}", encoding="utf-8")
    import spirrow_mindwire.executor_pool.remote_dispatch as rd

    real = inflight_lock
    monkeypatch.setattr(rd, "inflight_lock", lambda d: real(d, timeout_s=0.2))
    with inflight_lock(tmp_path), pytest.raises(InflightLockTimeoutError):
        _hook(tmp_path, 1)("req-1")
    assert _inflight(tmp_path) == {}
    assert RemoteDispatchLedger(tmp_path).load() == []


def test_concurrent_dispatch_and_recovery_lose_nothing(tmp_path: Path) -> None:
    (tmp_path / CONDUCTOR_INFLIGHT_FILENAME).write_text("{}", encoding="utf-8")
    # run-0 is outstanding and completed: recovery removes it while dispatches 1..N are added.
    _hook(tmp_path, 0)("req-0")
    errors: list[BaseException] = []

    def dispatch(n: int) -> None:
        try:
            _hook(tmp_path, n)(f"req-{n}")
        except BaseException as exc:  # pragma: no cover - reported below
            errors.append(exc)

    def recover() -> None:
        for _ in range(5):
            asyncio.run(recover_completed(tmp_path, _NotOthers()))  # type: ignore[arg-type]

    threads = [threading.Thread(target=dispatch, args=(n,)) for n in range(1, 21)]
    threads.append(threading.Thread(target=recover))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    want = {f"run-{n}" for n in range(1, 21)}
    assert {d.run_id for d in RemoteDispatchLedger(tmp_path).load()} == want
    assert set(_inflight(tmp_path)) == want
    assert not list(tmp_path.glob("*.tmp*"))


class _NotOthers:
    """Completed only for run-0's request, so recovery rewrites both files but must keep 1..N."""

    async def status(self, request_id: str) -> RequestRow | None:
        if request_id != "req-0":
            return None
        return RequestRow("req-0", "completed", state="done", completion_auth="token")


@pytest.mark.skipif(shutil.which("pwsh") is None, reason="pwsh not installed")
def test_python_holder_blocks_the_sweep_writer(tmp_path: Path) -> None:
    path = tmp_path / CONDUCTOR_INFLIGHT_FILENAME
    path.write_text("{}", encoding="utf-8")
    lib = (REPO / "deploy" / "lib" / "InflightLedger.ps1").as_posix()
    script = (
        f". '{lib}'; $r = Update-InflightLedger -Path '{path.as_posix()}' -NowIso "
        "'2026-12-26T00:00:00Z' -LockTimeoutMs 300 -Mutate { param($rows) "
        "$rows['x'] = [ordered]@{ project = 'p' } }; if ($r.ok) { exit 0 } else { exit 9 }"
    )
    with inflight_lock(tmp_path):
        held = subprocess.run(["pwsh", "-NoProfile", "-Command", script], check=False)
    assert held.returncode == 9
    assert path.read_text(encoding="utf-8") == "{}"
    free = subprocess.run(["pwsh", "-NoProfile", "-Command", script], check=False)
    assert free.returncode == 0
    assert "x" in _inflight(tmp_path)


def test_concurrent_direct_ledger_mutations_lose_nothing(tmp_path: Path) -> None:
    """PR #761 gate round 2, obj 5: the public add/remove take the writer lock themselves."""
    ledger = RemoteDispatchLedger(tmp_path)
    ledger.add(RemoteDispatch("run-0", EXECUTOR, "T-0", "req-0"))
    threads = [
        threading.Thread(
            target=lambda n=n: ledger.add(RemoteDispatch(f"run-{n}", EXECUTOR, f"T-{n}", None))
        )
        for n in range(1, 21)
    ]
    threads.append(threading.Thread(target=lambda: ledger.remove("run-0")))
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert {d.run_id for d in ledger.load()} == {f"run-{n}" for n in range(1, 21)}
