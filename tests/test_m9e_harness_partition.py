"""#688 gate round 1: the M-9f harness counters (Obj-1-1, Obj-1-4) and P5 PID publish (Obj-1-3)."""

from __future__ import annotations

import contextlib
import importlib.util
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")
pytest.importorskip("psutil")
import psutil

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "m9e_session_harness.py"
_spec = importlib.util.spec_from_file_location("m9e_session_harness_t688", _PATH)
assert _spec is not None and _spec.loader is not None
h: Any = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = h
_spec.loader.exec_module(h)

_ADDR = "192.0.2.10"
_KEEPS = ("ordinary words", "docs/a.md", "0123456789abcdef0123456789abcdef01234567")


def _st() -> Any:
    return h.StubState(
        ledger=h.Ledger(), marker="m9fmark", script=[], needles=(_ADDR,), keeps=_KEEPS
    )


def _tr(text: str) -> dict[str, Any]:
    return {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "t", "content": text}],
    }


def test_needle_in_system_only_is_counted_outside_a() -> None:
    req = {"system": f"addr {_ADDR}", "messages": [{"role": "user", "content": "clean"}]}
    assert h._partition(req, _st())["x_out"] == 1


def test_needle_in_assistant_only_is_not_counted() -> None:
    req = {"system": "clean", "messages": [{"role": "assistant", "content": f"addr {_ADDR}"}]}
    assert h._partition(req, _st())["x_out"] == 0


def _run(reqs: list[dict[str, Any]]) -> Any:
    st = _st()
    for req in reqs:
        st.ledger.add("req", **h._partition(req, st))
    return h.Run(st.ledger, st, 0, False, 0, 0, 0)


def test_repeated_ordinary_value_does_not_stand_for_missing_keeps() -> None:
    msgs = [_tr("ordinary words"), _tr("ordinary words"), _tr("ordinary words")]
    assert h.kept_distinct(_run([{"messages": msgs}])) == 1


def test_replayed_history_counts_each_keep_once_and_unions_across_requests() -> None:
    first = {"messages": [_tr("ordinary words docs/a.md")]}
    second = {"messages": [_tr("ordinary words docs/a.md"), _tr(_KEEPS[2])]}
    assert h.kept_distinct(_run([first])) == 2
    assert h.kept_distinct(_run([first, second])) == 3


def _owns(proc: subprocess.Popen[bytes], pid: int) -> bool:
    """``pid`` is ``proc`` or one of its descendants (a venv launcher may re-spawn python)."""
    if pid == proc.pid:
        return True
    with contextlib.suppress(psutil.Error):
        return pid in {c.pid for c in psutil.Process(proc.pid).children(recursive=True)}
    return False


def test_p5_child_publishes_a_complete_pid_atomically(tmp_path: Path) -> None:
    """The harness's own child source: the first observed contents are the running child's PID."""
    started = tmp_path / "started.pid"
    script = tmp_path / "child.py"
    script.write_text(h.p5_child_source(started), encoding="utf-8")
    proc = subprocess.Popen([sys.executable, "-I", str(script)])
    try:
        deadline = time.monotonic() + 30
        first = None
        while time.monotonic() < deadline and proc.poll() is None:
            if started.exists():
                first = started.read_text()
                break
            time.sleep(0.001)
        assert first is not None, "the child never published its PID"
        pid_s, ns_s = first.split()  # "<pid> <perf_counter_ns>", published whole
        assert int(pid_s) > 0 and int(ns_s) > 0
        assert proc.poll() is None  # observed while the child is still running
        assert _owns(proc, int(pid_s))
        assert not (tmp_path / "started.pid.tmp").exists()
    finally:
        with contextlib.suppress(psutil.Error):
            for c in psutil.Process(proc.pid).children(recursive=True):
                c.kill()
        proc.kill()
        proc.wait(timeout=10)


_STUCK = """
import asyncio, importlib.util, subprocess, sys
spec = importlib.util.spec_from_file_location("h", sys.argv[1])
h = importlib.util.module_from_spec(spec)
sys.modules["h"] = h
spec.loader.exec_module(h)
child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(600)"])
print(f"child={child.pid}", file=sys.stderr, flush=True)
h.OUT.extend(["x" * 100] * (int(sys.argv[3]) if len(sys.argv) > 3 else 0))
sup = h.P5Supervisor(cleanup_s=5.0, report_s=2.0)
sup.own(child.pid)
sup.arm(float(sys.argv[2]))

async def stuck():
    while True:
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            pass  # a driver whose cancellation cleanup never finishes

async def main():
    t = asyncio.create_task(stuck())
    await asyncio.sleep(0)
    t.cancel()
    await t  # hangs: only the supervisor can end this process

asyncio.run(main())
"""


def test_p5_supervisor_expiry_fails_and_ends_owned_processes(tmp_path: Path) -> None:
    script = tmp_path / "stuck.py"
    script.write_text(_STUCK, encoding="utf-8")
    t0 = time.monotonic()
    r = subprocess.run(
        [sys.executable, "-I", str(script), str(_PATH), "1.0"],
        capture_output=True,
        text=True,
        timeout=120,  # independent of the supervisor
    )
    assert time.monotonic() - t0 < 60
    assert r.returncode == h.P5_SUPERVISOR_EXIT
    out = r.stdout.splitlines()
    assert "p5_driver_stuck=1" in out
    assert "p5_verdict=0" in out
    assert "p5_supervisor_survivors=0" in out
    child = int(r.stderr.split("child=")[1].split()[0])
    gone = not psutil.pid_exists(child)
    if not gone:
        with contextlib.suppress(psutil.NoSuchProcess):
            gone = psutil.Process(child).status() == psutil.STATUS_ZOMBIE
    assert gone


def _run_stuck(tmp_path: Path, filler: int) -> subprocess.Popen[bytes]:
    script = tmp_path / "stuck.py"
    script.write_text(_STUCK, encoding="utf-8")
    return subprocess.Popen(
        [sys.executable, "-I", str(script), str(_PATH), "1.0", str(filler)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )


def test_p5_supervisor_exits_with_closed_stdout(tmp_path: Path) -> None:
    """#688 gate Obj-3-2: a consumer that closed its pipe cannot keep the harness alive."""
    proc = _run_stuck(tmp_path, 20000)
    assert proc.stdout is not None
    proc.stdout.close()
    try:
        assert proc.wait(timeout=60) == h.P5_SUPERVISOR_EXIT
    finally:
        proc.kill()


def test_p5_supervisor_exits_with_undrained_stdout(tmp_path: Path) -> None:
    """#688 gate Obj-3-2: a full pipe nobody reads cannot block the exit (2 MB > pipe buffer)."""
    proc = _run_stuck(tmp_path, 20000)
    try:
        assert proc.wait(timeout=60) == h.P5_SUPERVISOR_EXIT
    finally:
        proc.kill()
        assert proc.stdout is not None
        proc.stdout.close()


class _ReusedPid:
    """A process double whose PID now belongs to someone else: is_running() answers False."""

    pid = 4242

    def is_running(self) -> bool:
        return False

    def children(self, recursive: bool = False) -> list[Any]:
        raise AssertionError("descendants of a reused PID were enumerated")

    def terminate(self) -> None:
        raise AssertionError("a reused PID was signalled")

    def kill(self) -> None:
        raise AssertionError("a reused PID was signalled")


def test_p5_supervisor_skips_a_reused_pid() -> None:
    """#688 gate Obj-3-1: identity is checked against the registration handle before signalling."""
    sup = h.P5Supervisor(cleanup_s=0.1)
    sup.owned.append(_ReusedPid())
    assert sup._end_owned() == 0


def test_p5_supervisor_owns_by_handle_not_by_number() -> None:
    """The handle taken at registration stops matching once its process is gone."""
    # the child stays alive until stdin closes, so registration sees a live process
    child = subprocess.Popen(
        [sys.executable, "-I", "-c", "import sys; sys.stdin.read()"], stdin=subprocess.PIPE
    )
    sup = h.P5Supervisor(cleanup_s=0.1)
    try:
        sup.own(child.pid)
        assert len(sup.owned) == 1
        assert sup.owned[0].pid == child.pid
        assert sup.owned[0].is_running()
    finally:
        assert child.stdin is not None
        child.stdin.close()
        child.wait(timeout=30)
    assert all(isinstance(p, psutil.Process) for p in sup.owned)
    assert not any(p.is_running() for p in sup.owned)
    assert sup._end_owned() == 0


def test_p5_bound_has_one_source() -> None:
    import inspect

    for fn in (h.p5_case, h.p5_verdict, h.emit_p5):
        assert "40" not in inspect.getsource(fn).replace("P5_BOUND_S", "")
    assert h.P5_SUPERVISOR_S > h.P5_BOUND_S


_CASE_STUCK = """
import asyncio, importlib.util, subprocess, sys, time
from pathlib import Path
spec = importlib.util.spec_from_file_location("h", sys.argv[1])
h = importlib.util.module_from_spec(spec)
sys.modules["h"] = h
spec.loader.exec_module(h)
worktree = Path(sys.argv[2])
(worktree / ".m9e").mkdir(exist_ok=True)

class Killer:
    # stands in for a CliKiller whose intervention succeeded just before expiry (race)
    established_flag = True
    def release(self):
        pass

sup = h.P5Supervisor(
    cleanup_s=5.0,
    report_s=2.0,
    prefix="m9g2_r3_p5",
    extra=(
        ("m9g2_r3_k_established", 0),
        ("m9g2_stuck_run", 3),
        ("m9g2_runs_not_run", 17),
        ("m9g2_eval", h.EVAL["undecidable"]),
    ),
)

def stuck_run(coro):
    coro.close()
    child = subprocess.Popen([sys.executable, "-I", "-c", "import time; time.sleep(600)"])
    print(f"child={child.pid}", file=sys.stderr, flush=True)
    sup.own(child.pid)
    while True:  # a driver that never returns: only the supervisor can end this process
        time.sleep(1)

h.asyncio.run = stuck_run
end = h.Step("text")
read = h.Step("tool", "Read", {"file_path": str(worktree / "x.txt")})
h.p5_case(worktree, "m", ("v",), read, end, killer=Killer(), supervisor=sup, deadline_s=1.0)
print("p5_case returned", file=sys.stderr, flush=True)
"""


def test_p5_case_supervisor_expiry_fails_the_run(tmp_path: Path) -> None:
    """msg-15501 §2: p5_case arms its per-run supervisor; on expiry the run fails, is not counted
    as established even when the intervention had just succeeded, the remaining runs are
    recorded as not run, the owned process is ended, and the harness exits 70."""
    script = tmp_path / "case_stuck.py"
    script.write_text(_CASE_STUCK, encoding="utf-8")
    worktree = tmp_path / "wt"
    worktree.mkdir()
    t0 = time.monotonic()
    r = subprocess.run(
        [sys.executable, "-I", str(script), str(_PATH), str(worktree)],
        capture_output=True,
        text=True,
        timeout=120,  # independent of the supervisor
    )
    assert time.monotonic() - t0 < 60
    assert r.returncode == h.P5_SUPERVISOR_EXIT, r.stderr[-2000:]
    assert "p5_case returned" not in r.stderr
    out = r.stdout.splitlines()
    for line in (
        "m9g2_r3_p5_driver_stuck=1",
        "m9g2_r3_p5_verdict=0",
        "m9g2_r3_k_established=0",
        "m9g2_stuck_run=3",
        "m9g2_runs_not_run=17",
        f"m9g2_eval={h.EVAL['undecidable']}",
        "p5_supervisor_survivors=0",
    ):
        assert line in out
    assert "m9g2_r3_k_established=1" not in out
    child = int(r.stderr.split("child=")[1].split()[0])
    gone = not psutil.pid_exists(child)
    if not gone:
        with contextlib.suppress(psutil.NoSuchProcess):
            gone = psutil.Process(child).status() == psutil.STATUS_ZOMBIE
    assert gone


def test_p5_verdict_fails_a_stuck_driver() -> None:
    ok = {
        "started": 1,
        "reraised": 1,
        "child_gone": 1,
        "cli_gone": 1,
        "end_ms": 10,
        "values_after_cancel": 0,
    }
    assert h.p5_verdict(ok) == 1
    assert h.p5_verdict({**ok, "driver_stuck": 1}) == 0
