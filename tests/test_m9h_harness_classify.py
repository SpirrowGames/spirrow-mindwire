"""PR-gate #708 round 2 obj 3 / 5: the M-9h harness's E4 control and E6 classifications.

Thread T-agent-context-redaction-and-post-chokepoint. An unestablished observation is -1 (or not
established), never a pass, a valid negative control, or a surviving child.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if "m9e_session_harness" in sys.modules:
    hm: Any = sys.modules["m9e_session_harness"]
else:
    _spec = importlib.util.spec_from_file_location(
        "m9e_session_harness", ROOT / "scripts" / "m9e_session_harness.py"
    )
    assert _spec and _spec.loader
    hm = importlib.util.module_from_spec(_spec)
    sys.modules["m9e_session_harness"] = hm
    _spec.loader.exec_module(hm)

JOB = 900


class Ops:
    def __init__(
        self, *, open_fails: bool = False, wait: Any = True, signaled: Any = False
    ) -> None:
        self.open_fails, self._wait, self._signaled = open_fails, wait, signaled

    def open_process(self, pid: int) -> int:
        if self.open_fails:
            raise OSError("OpenProcess")
        return 77

    def _answer(self, v: Any) -> bool:
        if isinstance(v, BaseException):
            raise v
        return bool(v)

    def wait(self, h: int, timeout_s: float) -> bool:
        return self._answer(self._wait)

    def signaled(self, h: int) -> bool:
        return self._answer(self._signaled)

    def in_job(self, h: int, job: int) -> bool:
        return True


def _pidfile(tmp_path: Path, present: bool = True) -> Path:
    p = tmp_path / "child.pid"
    if present:
        p.write_text("4242 1\n", encoding="utf-8")
    return p


def _before(tmp_path: Path, ops: Ops, *, present: bool = True, expect_exit: bool) -> dict[str, Any]:
    obs: dict[str, Any] = {}
    killer = SimpleNamespace(ops=ops, job=JOB)
    hm.child_before_cancel(_pidfile(tmp_path, present), killer, obs, expect_exit=expect_exit)
    return obs


def test_control_established() -> None:
    assert hm.control_established({"ready": 1, "handle_opened": 1, "self_exit": 1})
    for o in (
        {"ready": 1, "handle_opened": 1, "self_exit": 0},
        {"ready": 1, "handle_opened": 1, "self_exit": -1},
        {"ready": 1, "handle_opened": 0},
        {"ready": 0},
        {},
    ):
        assert not hm.control_established(o)


@pytest.mark.parametrize(
    ("ops", "self_exit"),
    [(Ops(wait=True), 1), (Ops(wait=False), 0), (Ops(wait=OSError("WAIT_FAILED")), -1)],
    ids=["exited", "timed_out", "wait_failed"],
)
def test_control_self_exit_outcomes(tmp_path: Path, ops: Ops, self_exit: int) -> None:
    obs = _before(tmp_path, ops, expect_exit=True)
    assert obs["self_exit"] == self_exit
    assert hm.control_established(obs) is (self_exit == 1)


def test_control_without_readiness_is_not_established(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    clock = iter([0.0, 100.0, 100.0, 100.0])
    monkeypatch.setattr(hm.time, "monotonic", lambda: next(clock))
    obs = _before(tmp_path, Ops(), present=False, expect_exit=True)
    assert obs["ready"] == 0
    assert not hm.control_established(obs)


def test_control_without_a_handle_is_not_established(tmp_path: Path) -> None:
    obs = _before(tmp_path, Ops(open_fails=True), expect_exit=True)
    assert obs["handle_opened"] == 0
    assert not hm.control_established(obs)


def test_failed_liveness_wait_is_unavailable_and_never_a_pass(tmp_path: Path) -> None:
    obs = _before(tmp_path, Ops(signaled=OSError("WAIT_FAILED")), expect_exit=False)
    assert obs["alive_before_cancel"] == -1
    obs.update(child_ended=1, job_active=0, in_job=1)
    assert not hm.child_pass(True, 1, obs)
    assert hm.child_pass(True, 1, {**obs, "alive_before_cancel": 1})


def _run(**kw: Any) -> Any:
    base = {"exit_code": 0, "timed_out": False, "results": 1, "result_error": 0}
    base.update(kw)
    return SimpleNamespace(**base)


def test_session_normal_end() -> None:
    assert hm.session_normal_end(_run())
    for kw in ({"timed_out": True}, {"exit_code": 1}, {"results": 0}, {"result_error": 1}):
        assert not hm.session_normal_end(_run(**kw)), kw


class _Proc:
    def __init__(self, argv: list[str], running: Any = True) -> None:
        self.argv, self.running = argv, running

    def cmdline(self) -> list[str]:
        return self.argv

    def is_running(self) -> bool:
        if isinstance(self.running, BaseException):
            raise self.running
        return bool(self.running)


def _watch(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, proc: Any) -> Any:
    pidfile = _pidfile(tmp_path)

    def make(pid: int) -> Any:
        if isinstance(proc, BaseException):
            raise proc
        return proc

    monkeypatch.setattr(hm.psutil, "Process", make)
    w = hm.ChildWatch(pidfile, timeout_s=5).start()
    w._t.join(5)
    return w, pidfile


def test_child_watch_validated_child_survives(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pidfile = _pidfile(tmp_path)
    monkeypatch.setattr(hm.psutil, "Process", lambda pid: _Proc(hm.bg_child_argv(pidfile, "sleep")))
    w = hm.ChildWatch(pidfile, timeout_s=5).start()
    w._t.join(5)
    assert w.survives() == 1
    assert hm.e6_survival(True, w) == 1
    assert hm.e6_survival(False, w) == -1


def test_child_watch_ended_or_reused_pid_is_not_a_survivor(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pidfile = _pidfile(tmp_path)
    monkeypatch.setattr(
        hm.psutil, "Process", lambda pid: _Proc(hm.bg_child_argv(pidfile, "sleep"), False)
    )
    w = hm.ChildWatch(pidfile, timeout_s=5).start()
    w._t.join(5)
    assert hm.e6_survival(True, w) == 0


def test_child_watch_other_process_is_not_the_child(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    w, _ = _watch(monkeypatch, tmp_path, _Proc(["notepad.exe"]))
    assert w.proc is None
    assert hm.e6_survival(True, w) == -1


def test_child_watch_vanished_pid_is_unobserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    w, _ = _watch(monkeypatch, tmp_path, OSError("NoSuchProcess"))
    assert hm.e6_survival(True, w) == -1


def test_child_watch_without_pidfile_is_unobserved(tmp_path: Path) -> None:
    w = hm.ChildWatch(tmp_path / "missing.pid", timeout_s=0.05).start()
    w._t.join(5)
    w.stop()
    assert hm.e6_survival(True, w) == -1


def test_child_watch_is_running_failure_is_unobserved(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pidfile = _pidfile(tmp_path)
    monkeypatch.setattr(
        hm.psutil,
        "Process",
        lambda pid: _Proc(hm.bg_child_argv(pidfile, "sleep"), OSError("access")),
    )
    w = hm.ChildWatch(pidfile, timeout_s=5).start()
    w._t.join(5)
    assert hm.e6_survival(True, w) == -1


def test_child_watch_unrelated_process_naming_the_pidfile_is_rejected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Round 3 obj 1: naming the pid file is not identity; the whole argv must match."""
    pidfile = _pidfile(tmp_path)
    want = hm.bg_child_argv(pidfile, "sleep")
    bad = [
        ["other.exe", pidfile.as_posix()],
        ["other.exe", "-I", want[2], want[3], "sleep"],
        [want[0], "-I", (tmp_path / "evil.py").as_posix(), want[3], "sleep"],
        [want[0], "-I", want[2], want[3], "exit"],
        [want[0], want[2], want[3], "sleep"],
        [*want, "extra"],
    ]
    for argv in bad:
        monkeypatch.setattr(hm.psutil, "Process", lambda pid, a=argv: _Proc(a))
        assert hm.ChildWatch.validate(pidfile, "sleep") is None, argv
    monkeypatch.setattr(hm.psutil, "Process", lambda pid: _Proc(want))
    assert hm.ChildWatch.validate(pidfile, "sleep") is not None


def test_child_watch_path_elements_compare_normalised(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    pidfile = _pidfile(tmp_path)
    want = hm.bg_child_argv(pidfile, "sleep")
    native = [str(Path(want[0])), "-I", str(Path(want[2])), str(Path(want[3])), "sleep"]
    monkeypatch.setattr(hm.psutil, "Process", lambda pid: _Proc(native))
    assert hm.ChildWatch.validate(pidfile, "sleep") is not None


def test_bg_child_step_runs_exactly_the_validated_argv(tmp_path: Path) -> None:
    pidfile = tmp_path / "c.pid"
    py, flag, sp, pf, md = hm.bg_child_argv(pidfile, "sleep")
    cmd = hm.bg_child_step(pidfile, "sleep").input["command"]
    assert cmd == f'"{py}" {flag} "{sp}" "{pf}" {md} </dev/null >/dev/null 2>&1 &'
