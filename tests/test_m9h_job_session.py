"""M-9h E5: the failure branches of the session side of the job launcher.

Thread T-agent-context-redaction-and-post-chokepoint, msg-12281 E5 as amended by msg-12283..12289
(go msg-12290). The branch tests use injected Windows calls and run everywhere; the tests that
drive the real launcher need Windows and the .NET Framework ``csc`` and are skipped elsewhere.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


js: Any = _load("m9h_job_session")
lh: Any = _load("m9h_launcher_harness")

needs_launcher = pytest.mark.skipif(
    lh.find_csc() is None, reason="needs Windows and the .NET Framework csc"
)

LAUNCHER, JOB_V, CLI_V = 100, 7, 8
LAUNCHER_PID, CLI_PID = 4000, 4001


class FakeOps:
    """Injected kernel32: handle numbers, a call log, and per-call failures."""

    def __init__(self, **fail: bool) -> None:
        self.fail = fail
        self.log: list[tuple[str, int]] = []
        self.next = 200
        self.pids: dict[int, int] = {LAUNCHER: LAUNCHER_PID}
        self.kind: dict[int, str] = {LAUNCHER: "launcher"}
        self.cli_signaled = False
        self.launcher_signaled = False
        self.active = [1]  # successive job_active answers; the last repeats
        self.in_job_answer = {"launcher": True, "cli": True}
        self.cli_pid = CLI_PID

    def duplicate_from(self, src: int | None, value: int) -> int:
        kind = {JOB_V: "job", CLI_V: "cli"}[value]
        if self.fail.get(f"dup_{kind}"):
            raise OSError("dup")
        self.next += 1
        h = self.next
        self.kind[h] = kind
        if kind == "cli":
            self.pids[h] = self.cli_pid
        self.log.append((f"dup_{kind}", h))
        return h

    def pid_of(self, h: int) -> int:
        return self.pids.get(h, 0)

    def signaled(self, h: int) -> bool:
        k = self.kind.get(h)
        return self.cli_signaled if k == "cli" else self.launcher_signaled

    def wait(self, h: int, timeout_s: float) -> bool:
        self.log.append(("wait", h))
        return self.signaled(h)

    def terminate_process(self, h: int, code: int) -> None:
        self.log.append(("terminate_process", h))
        if self.fail.get("terminate_process"):
            raise OSError("tp")
        self.launcher_signaled = True

    def terminate_job(self, job: int, code: int) -> None:
        self.log.append(("terminate_job", job))
        if self.fail.get("terminate_job"):
            raise OSError("tj")
        self.cli_signaled = True

    def job_active(self, job: int) -> int:
        if self.fail.get("job_query"):
            raise OSError("q")
        return self.active.pop(0) if len(self.active) > 1 else self.active[0]

    def in_job(self, proc: int, job: int) -> bool:
        return self.in_job_answer[self.kind[proc]]

    def close(self, h: int) -> None:
        self.log.append(("close", h))

    def closes(self) -> list[int]:
        return [h for op, h in self.log if op == "close"]


class Clock:
    def __init__(self) -> None:
        self.t = 0

    def __call__(self) -> int:
        return self.t

    def sleep(self, s: float) -> None:
        self.t += int(s * 1e9)

    async def asleep(self, s: float) -> None:
        self.t += int(s * 1e9)


def _killer(tmp_path: Path, ops: FakeOps, **kw: Any) -> Any:
    clock = Clock()
    k = js.JobKiller(
        js.LauncherTrial(tmp_path),
        ops=ops,
        platform="win32",
        now=clock,
        sync_sleep=clock.sleep,
        sleep=clock.asleep,
        **kw,
    )
    k.launcher, k.launcher_pid = LAUNCHER, LAUNCHER_PID
    return k


def _record(k: Any, **over: Any) -> None:
    rec = {
        "nonce": k.trial.nonce,
        "launcher_pid": LAUNCHER_PID,
        "cli_pid": CLI_PID,
        "cli_handle": CLI_V,
        "job_handle": JOB_V,
        "t_job": 10,
        "t_spawn": 20,
    }
    rec.update(over)
    (k.trial.dir / f"record-{k.trial.nonce}.json").write_text(json.dumps(rec), encoding="utf-8")


def _accepted(k: Any) -> None:
    body = json.dumps({"nonce": k.trial.nonce, "t": 1})
    (k.trial.dir / f"accepted-{k.trial.nonce}.json").write_text(body, encoding="utf-8")


def _aborted_in_order(ops: FakeOps, k: Any) -> None:
    """msg-12285: own duplicates closed BEFORE the launcher is terminated, then waited for."""
    i_term = ops.log.index(("terminate_process", LAUNCHER))
    for op, h in ops.log:
        if op.startswith("dup_"):
            assert ("close", h) in ops.log[:i_term]
    assert ("wait", LAUNCHER) in ops.log[i_term:]
    assert k.job is None and k.cli is None
    assert k.abort == "ok"


# ---------------------------------------------------------------------- capture: success


def test_capture_takes_over_only_after_accepted(tmp_path: Path) -> None:
    ops = FakeOps()
    k = _killer(tmp_path, ops)
    _record(k)
    _accepted(k)
    assert k.capture_from_launcher()
    assert k.capture_fail == "" and k.acked and k.accepted
    assert k.job_before_spawn and k.cli_in_job and k.launcher_in_job
    assert k.cli_pid == CLI_PID
    assert (k.trial.dir / f"ack-{k.trial.nonce}").read_text(encoding="utf-8") == k.trial.nonce
    assert ("terminate_process", LAUNCHER) not in ops.log


# ---------------------------------------------------------------------- capture: refusals


def test_no_record_refuses_without_ack(tmp_path: Path) -> None:
    ops = FakeOps()
    k = _killer(tmp_path, ops)
    assert not k.capture_from_launcher()
    assert k.capture_fail == "no_record"
    assert not k.acked and not k.trial.exists(f"ack-{k.trial.nonce}")
    _aborted_in_order(ops, k)


@pytest.mark.parametrize(
    "over",
    [{"nonce": "0" * 32}, {"launcher_pid": LAUNCHER_PID + 1}],
    ids=["other_nonce", "launcher_pid_mismatch"],
)
def test_record_of_another_trial_or_process_is_refused(tmp_path: Path, over: Any) -> None:
    ops = FakeOps()
    k = _killer(tmp_path, ops)
    _record(k, **over)
    assert not k.capture_from_launcher()
    assert k.capture_fail in ("no_record", "record_mismatch")
    assert not k.acked
    _aborted_in_order(ops, k)


def test_half_written_record_is_refused(tmp_path: Path) -> None:
    ops = FakeOps()
    k = _killer(tmp_path, ops)
    (k.trial.dir / f"record-{k.trial.nonce}.json").write_text('{"nonce": "', encoding="utf-8")
    assert not k.capture_from_launcher()
    assert k.capture_fail == "no_record" and not k.acked


@pytest.mark.parametrize(
    ("fail", "reason"),
    [
        ({"dup_job": True}, "job_dup_failed"),
        ({"job_query": True}, "job_query_failed"),
        ({"dup_cli": True}, "cli_dup_failed"),
    ],
)
def test_duplication_or_query_failure_aborts_in_order(
    tmp_path: Path, fail: dict[str, bool], reason: str
) -> None:
    ops = FakeOps(**fail)
    k = _killer(tmp_path, ops)
    _record(k)
    assert not k.capture_from_launcher()
    assert k.capture_fail == reason and not k.acked
    _aborted_in_order(ops, k)


def test_failure_mid_duplication_closes_the_held_job_first(tmp_path: Path) -> None:
    """msg-12285 Obj-31-3: job duplicated, CLI duplicate fails -> job closed, then terminate."""
    ops = FakeOps(dup_cli=True)
    k = _killer(tmp_path, ops)
    _record(k)
    assert not k.capture_from_launcher()
    job = next(h for op, h in ops.log if op == "dup_job")
    assert ops.log.index(("close", job)) < ops.log.index(("terminate_process", LAUNCHER))


@pytest.mark.parametrize(
    ("who", "reason"), [("launcher", "launcher_not_in_job"), ("cli", "cli_not_in_job")]
)
def test_membership_not_confirmed_is_refused(tmp_path: Path, who: str, reason: str) -> None:
    ops = FakeOps()
    ops.in_job_answer[who] = False
    k = _killer(tmp_path, ops)
    _record(k)
    assert not k.capture_from_launcher()
    assert k.capture_fail == reason and not k.acked
    _aborted_in_order(ops, k)


def test_cli_identity_mismatch_is_refused(tmp_path: Path) -> None:
    ops = FakeOps()
    ops.cli_pid = CLI_PID + 5
    k = _killer(tmp_path, ops)
    _record(k)
    assert not k.capture_from_launcher()
    assert k.capture_fail == "cli_identity"
    _aborted_in_order(ops, k)


def test_ack_without_accepted_is_not_a_take_over(tmp_path: Path) -> None:
    """msg-12287 Obj-32-2: an ack the launcher did not accept within 2 s is a failed run."""
    ops = FakeOps()
    k = _killer(tmp_path, ops)
    _record(k)
    assert not k.capture_from_launcher()
    assert k.acked and not k.accepted
    assert k.capture_fail == "no_accepted"
    _aborted_in_order(ops, k)
    assert k.established(10**12, True) == (False, "capture:no_accepted")


def test_terminate_failure_of_a_live_launcher_is_recorded(tmp_path: Path) -> None:
    ops = FakeOps(terminate_process=True)
    k = _killer(tmp_path, ops)
    assert not k.capture_from_launcher()
    assert k.abort == "terminate_failed"


def test_capture_codes_are_distinct() -> None:
    """PR-gate #708 round 2 obj 2: every refusal reason has its own number (none falls to 99)."""
    assert len(set(js.CAPTURE.values())) == len(js.CAPTURE)
    assert 99 not in js.CAPTURE.values()


def test_failed_launcher_wait_is_recorded_and_capture_still_refuses(tmp_path: Path) -> None:
    """PR-gate #708 round 2 obj 1: terminate succeeds, the final wait fails -> wait_failed,
    the original refusal reason is kept and capture returns False (no exception)."""
    ops = FakeOps()
    ops.cli_pid = CLI_PID + 5
    k = _killer(tmp_path, ops)
    _record(k)

    def failed(h: int, timeout_s: float) -> bool:
        ops.log.append(("wait", h))
        raise OSError("WaitForSingleObject")

    ops.wait = failed  # type: ignore[method-assign]
    assert k.capture_from_launcher() is False
    assert k.capture_fail == "cli_identity"
    assert k.abort == "wait_failed"
    assert ("terminate_process", LAUNCHER) in ops.log


def test_not_windows_does_not_capture(tmp_path: Path) -> None:
    k = js.JobKiller(js.LauncherTrial(tmp_path), platform="linux")
    assert not k.capture(object())
    assert k.capture_fail == "not_windows"
    asyncio.run(k.intervene())
    assert k.request == "no_handle"


def test_non_popen_process_is_refused(tmp_path: Path) -> None:
    k = js.JobKiller(js.LauncherTrial(tmp_path), ops=FakeOps(), platform="win32")
    assert not k.capture(object())
    assert k.capture_fail == "no_popen"


# ---------------------------------------------------------------------- intervene


def _captured(tmp_path: Path, ops: FakeOps) -> Any:
    k = _killer(tmp_path, ops)
    _record(k)
    _accepted(k)
    assert k.capture_from_launcher()
    return k


def test_intervene_needs_cli_exit_and_empty_job(tmp_path: Path) -> None:
    ops = FakeOps()
    k = _captured(tmp_path, ops)
    ops.active = [1, 1, 2, 0]
    asyncio.run(k.intervene())
    assert k.request == "ok" and k.confirm == "ok"
    assert k.cli_exit_seen and k.job_active_after == 0
    assert ops.log.count(("terminate_job", k.job)) == 1
    assert k.established(k.confirm_ns + 1, True) == (True, "ok")


def test_cli_exit_alone_is_not_confirmation(tmp_path: Path) -> None:
    """msg-12281 Obj-29-3: the CLI's wait returned but ActiveProcesses stays > 0 -> timeout."""
    ops = FakeOps()
    k = _captured(tmp_path, ops)
    ops.active = [1]
    asyncio.run(k.intervene())
    assert k.request == "ok" and k.confirm == "timeout"
    assert k.cli_exit_seen and k.job_active_after == 1
    assert k.established(10**15, True)[0] is False


def test_cli_already_exited(tmp_path: Path) -> None:
    ops = FakeOps()
    k = _captured(tmp_path, ops)
    ops.cli_signaled = True
    asyncio.run(k.intervene())
    assert k.request == "already_exited"
    assert ("terminate_job", k.job) not in ops.log


def test_terminate_job_failure(tmp_path: Path) -> None:
    ops = FakeOps(terminate_job=True)
    k = _captured(tmp_path, ops)
    asyncio.run(k.intervene())
    assert k.request == "failed" and k.confirm == "not_run"


def test_interrupted_while_waiting(tmp_path: Path) -> None:
    ops = FakeOps()
    k = _captured(tmp_path, ops)
    ops.active = [1]

    async def cancelled_sleep(_s: float) -> None:
        raise asyncio.CancelledError

    k.sleep = cancelled_sleep
    asyncio.run(k.intervene())
    assert k.request == "ok" and k.confirm == "interrupted"


def test_every_caller_shares_one_intervention(tmp_path: Path) -> None:
    ops = FakeOps()
    k = _captured(tmp_path, ops)
    ops.active = [0]

    async def two() -> None:
        await asyncio.gather(k.intervene(), k.intervene())

    asyncio.run(two())
    assert k.calls == 2
    assert sum(1 for op, _h in ops.log if op == "terminate_job") == 1


def test_release_closes_each_reference_once(tmp_path: Path) -> None:
    ops = FakeOps()
    k = _captured(tmp_path, ops)
    held = {k.cli, k.job, k.launcher}
    k.release()
    k.release()
    assert sorted(ops.closes()) == sorted(held)


# ---------------------------------------------------------------------- the real launcher (E5)


@pytest.fixture(scope="module")
def exe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return Path(lh.build_launcher(tmp_path_factory.mktemp("m9h-build")))


def _spawn(exe: Path, t: Any, args: list[str], **extra: str) -> subprocess.Popen[bytes]:
    env = dict(**__import__("os").environ)
    env.update(t.env(lh.base_python(), 3000, **extra))
    env["M9H_TARGET_ARGS"] = subprocess.list2cmdline(lh._fake(*args))
    return subprocess.Popen(
        [str(exe)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


@needs_launcher
@pytest.mark.parametrize(
    ("fail", "code"),
    [("job_create", 0xE0D1), ("job_assign", 0xE0D2), ("std_inherit", 0xE0D3)],
    ids=["create", "assign", "std_inherit"],  # std_inherit: PR-gate #708 obj 8
)
def test_job_failure_starts_no_cli(exe: Path, tmp_path: Path, fail: str, code: int) -> None:
    t = js.LauncherTrial(tmp_path)
    pidfile = t.dir / "child-pid"
    p = _spawn(exe, t, ["spawnchild", str(pidfile)], M9H_TEST_FAIL=fail)
    out, _err = p.communicate(timeout=15)
    assert p.returncode == code
    assert out == b""
    time.sleep(1.0)  # a started fake CLI would have written its child's pid by now
    assert not pidfile.exists()
    assert sorted(x.name for x in t.dir.iterdir()) == []  # no record either


def _independent(w: Any, t: Any, p: subprocess.Popen[bytes]) -> tuple[int, int]:
    """Test-owned handles on the fake CLI and its child (never the session's)."""
    rec = None
    end = time.monotonic() + 10
    while rec is None and time.monotonic() < end:
        rec = t.read(f"record-{t.nonce}.json")
        time.sleep(0.01)
    assert rec is not None
    cli = w.open_process(int(rec["cli_pid"]))
    pidfile = t.dir / "child-pid"
    while not pidfile.exists() and time.monotonic() < end:
        time.sleep(0.01)
    child = w.open_process(int(pidfile.read_text(encoding="utf-8")))
    return cli, child


@needs_launcher
def test_failure_mid_duplication_reclaims_cli_and_child(exe: Path, tmp_path: Path) -> None:
    """msg-12285 Obj-31-3: the session holds the job duplicate and fails on the CLI duplicate;
    it closes its own duplicates, stops the launcher, and the job is reclaimed."""
    w = lh.Win()
    t = js.LauncherTrial(tmp_path)
    p = _spawn(exe, t, ["spawnchild", str(t.dir / "child-pid")])
    cli, child = _independent(w, t, p)
    try:
        k = js.JobKiller(t, platform="win32", inject="cli_dup")
        k.ops = js.WinJobOps()
        k.launcher = k.ops.duplicate_from(None, int(p._handle))  # type: ignore[attr-defined]
        k.launcher_pid = k.ops.pid_of(k.launcher)
        assert not k.capture_from_launcher()
        assert k.capture_fail == "cli_dup_failed" and not k.acked
        assert k.abort == "ok"
        assert w.wait(cli, 10) and w.wait(child, 10)
        k.release()
    finally:
        for h in (cli, child):
            w.close(h)
        p.kill()
        p.communicate(timeout=10)


@needs_launcher
def test_connect_failure_leaving_the_launcher_is_reclaimed(exe: Path, tmp_path: Path) -> None:
    """msg-12285 Obj-31-3: a caller that never takes a reference nor acks (an SDK that failed
    connect() and left the launcher running): the launcher's own watchdog reclaims the job."""
    w = lh.Win()
    t = js.LauncherTrial(tmp_path)
    p = _spawn(exe, t, ["spawnchild", str(t.dir / "child-pid")])
    cli, child = _independent(w, t, p)
    try:
        assert w.alive(cli) and w.alive(child)
        assert p.wait(15) == lh.EXIT_EXPIRED
        assert w.wait(cli, 10) and w.wait(child, 10)
        assert not t.exists(f"accepted-{t.nonce}.json")
    finally:
        for h in (cli, child):
            w.close(h)
        p.communicate(timeout=10)


# ---------------------------------------------------------------- deadlines and wait results


def test_poll_rejects_a_first_success_observed_after_the_deadline(tmp_path: Path) -> None:
    """PR-gate #708 obj 3: the deadline is checked on the observation, before success."""
    k = _killer(tmp_path, FakeOps())

    def late() -> str:
        k.now.t += int(2.1e9)
        return "accepted"

    assert k._poll(late, 2.0) is None


def test_poll_accepts_a_success_observed_within_the_deadline(tmp_path: Path) -> None:
    k = _killer(tmp_path, FakeOps())

    def on_time() -> str:
        k.now.t += int(1.9e9)
        return "accepted"

    assert k._poll(on_time, 2.0) == "accepted"


def test_empty_job_first_observed_after_the_deadline_is_a_timeout(tmp_path: Path) -> None:
    """PR-gate #708 obj 3: a late empty job is not "ok" and is not established."""
    ops = FakeOps()
    k = _captured(tmp_path, ops)
    clock = k.now

    def late_active(job: int) -> int:
        clock.t += int((k.timeout_s + 0.1) * 1e9)
        return 0

    ops.job_active = late_active  # type: ignore[method-assign]
    asyncio.run(k.intervene())
    assert k.request == "ok" and k.confirm == "timeout"
    assert k.established(10**15, True)[0] is False


class _FakeK32:
    def __init__(self, rc: int) -> None:
        self.rc = rc

    def WaitForSingleObject(self, h: int, ms: int) -> int:  # noqa: N802 - kernel32 name
        return self.rc


def _win_ops(rc: int) -> Any:
    ops = object.__new__(js.WinJobOps)
    ops._k = _FakeK32(rc)
    ops._err = lambda name: OSError(name)
    return ops


def test_wait_results_are_distinguished() -> None:
    """PR-gate #708 obj 4: WAIT_OBJECT_0 / WAIT_TIMEOUT / WAIT_FAILED are three answers."""
    assert _win_ops(js.WAIT_OBJECT_0).signaled(1) is True
    assert _win_ops(js.WAIT_TIMEOUT).signaled(1) is False
    assert _win_ops(js.WAIT_OBJECT_0).wait(1, 0.1) is True
    assert _win_ops(js.WAIT_TIMEOUT).wait(1, 0.1) is False
    with pytest.raises(OSError):
        _win_ops(0xFFFFFFFF).signaled(1)
    with pytest.raises(OSError):
        _win_ops(0xFFFFFFFF).wait(1, 0.1)


def test_failed_wait_does_not_let_the_cli_termination_proceed(tmp_path: Path) -> None:
    """PR-gate #708 obj 4: a failed pre-intervention wait is "failed", not a live CLI."""
    ops = FakeOps()
    k = _captured(tmp_path, ops)

    def failed(h: int) -> bool:
        raise OSError("WaitForSingleObject")

    ops.signaled = failed  # type: ignore[method-assign]
    asyncio.run(k.intervene())
    assert k.request == "failed"
    assert ("terminate_job", k.job) not in ops.log


@pytest.mark.parametrize(
    "over",
    [{"t_job": None}, {"t_spawn": "20"}, {"cli_handle": None}, {"job_handle": True}],
    ids=["t_job_null", "t_spawn_str", "cli_handle_null", "job_handle_bool"],
)
def test_malformed_record_aborts_in_order_before_any_duplicate(tmp_path: Path, over: Any) -> None:
    """PR-gate #708 obj 2: a malformed record is refused before duplication, in order."""
    ops = FakeOps()
    k = _killer(tmp_path, ops)
    _record(k, **over)
    _accepted(k)
    assert not k.capture_from_launcher()
    assert k.capture_fail == "record_malformed"
    assert js.CAPTURE["record_malformed"] == 17
    assert not any(op.startswith("dup_") for op, _ in ops.log)
    _aborted_in_order(ops, k)


def test_ack_publication_failure_aborts_in_order(tmp_path: Path) -> None:
    """PR-gate #708 obj 2: both duplicates held, ack fails -> closed before terminate."""
    ops = FakeOps()
    k = _killer(tmp_path, ops, inject="ack")
    _record(k)
    _accepted(k)
    assert not k.capture_from_launcher()
    assert k.capture_fail == "ack_failed" and not k.acked
    assert js.CAPTURE["ack_failed"] == 18
    assert [op for op, _ in ops.log if op.startswith("dup_")] == ["dup_job", "dup_cli"]
    _aborted_in_order(ops, k)


# ------------------------------------------- capture(): the SDK-facing entry (PR-gate #708 obj 9)

SRC_V = 55


class _SrcHandle(int):
    closed = False


class CaptureOps(FakeOps):
    """FakeOps that also duplicates the launcher's own handle from this process."""

    def __init__(self, launcher_pid: int, **fail: bool) -> None:
        super().__init__(**fail)
        self.launcher_pid = launcher_pid

    def duplicate_from(self, src: int | None, value: int) -> int:
        if src is None and value == SRC_V:
            if self.fail.get("dup_launcher"):
                raise OSError("dup")
            self.log.append(("dup_launcher", LAUNCHER))
            self.pids[LAUNCHER] = self.launcher_pid
            return LAUNCHER
        return super().duplicate_from(src, value)


class _Transport:
    def __init__(self, popen: Any) -> None:
        self.popen = popen

    def get_extra_info(self, name: str) -> Any:
        return self.popen if name == "subprocess" else None


def _anyio_shaped(popen: Any) -> Any:
    """The shape capture() reads: anyio_process._process._transport.get_extra_info(...)."""
    inner = type("P", (), {})()
    inner._transport = _Transport(popen)
    outer = type("A", (), {})()
    outer._process = inner
    return outer


@pytest.fixture
def popen() -> Any:
    p = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    saved = getattr(p, "_handle", None)
    p._handle = _SrcHandle(SRC_V)  # type: ignore[attr-defined]
    try:
        yield p
    finally:
        if saved is not None:
            p._handle = saved  # type: ignore[attr-defined]
        else:
            del p._handle  # type: ignore[attr-defined]
        p.kill()
        p.wait()


def _sdk_killer(tmp_path: Path, ops: Any) -> Any:
    clock = Clock()
    return js.JobKiller(
        js.LauncherTrial(tmp_path),
        ops=ops,
        platform="win32",
        now=clock,
        sync_sleep=clock.sleep,
        sleep=clock.asleep,
    )


def test_capture_through_the_transport_takes_over(tmp_path: Path, popen: Any) -> None:
    ops = CaptureOps(popen.pid)
    k = _sdk_killer(tmp_path, ops)
    _record(k, launcher_pid=popen.pid)
    _accepted(k)
    assert k.capture(_anyio_shaped(popen))
    assert k.capture_fail == "" and k.accepted
    assert k.launcher == LAUNCHER and k.launcher_pid == popen.pid
    assert ops.log[0] == ("dup_launcher", LAUNCHER)


def test_capture_refuses_a_closed_source_handle(tmp_path: Path, popen: Any) -> None:
    popen._handle.closed = True
    ops = CaptureOps(popen.pid)
    k = _sdk_killer(tmp_path, ops)
    assert not k.capture(_anyio_shaped(popen))
    assert k.capture_fail == "source_closed" and ops.log == []


def test_capture_refuses_a_reaped_process(tmp_path: Path, popen: Any) -> None:
    ops = CaptureOps(popen.pid)
    k = _sdk_killer(tmp_path, ops)
    popen.returncode = 0
    try:
        assert not k.capture(_anyio_shaped(popen))
    finally:
        popen.returncode = None
    assert k.capture_fail == "reaped" and ops.log == []


def test_capture_refuses_a_failed_launcher_duplicate(tmp_path: Path, popen: Any) -> None:
    ops = CaptureOps(popen.pid, dup_launcher=True)
    k = _sdk_killer(tmp_path, ops)
    assert not k.capture(_anyio_shaped(popen))
    assert k.capture_fail == "launcher_dup_failed" and k.launcher is None


def test_capture_refuses_a_launcher_identity_mismatch(tmp_path: Path, popen: Any) -> None:
    ops = CaptureOps(popen.pid + 1)
    k = _sdk_killer(tmp_path, ops)
    assert not k.capture(_anyio_shaped(popen))
    assert k.capture_fail == "launcher_identity"
    assert not any(op in ("dup_job", "dup_cli") for op, _ in ops.log)
