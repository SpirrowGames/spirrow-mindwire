"""M-9h E0: the launcher on its own, without the SDK (Windows only; experiment only).

Thread T-agent-context-redaction-and-post-chokepoint: msg-12283 (E0 first, three references,
nonce-bound record), msg-12285 (KILL_ON_JOB_CLOSE kept, only the standard handles inherited,
per-case pass conditions), msg-12287 (expiry = TerminateJobObject with a fixed code, checked from
outside the job; ``accepted-<nonce>``), msg-12289 (look for the ack, then read the clock), and
Einstein's go msg-12290 (Obj-34-1: an accepting case states both "ack present" and "t before the
deadline"). Nothing here touches ``spirrow_mindwire.redaction``, a wrapper or a role builder.

The launcher is ``scripts/m9h_launcher.cs``, built with the .NET Framework ``csc`` at run time
into a caller-chosen directory; the binary is never committed.
``python scripts/m9h_launcher_harness.py <outdir>`` builds it there, runs every E0 case and
prints one line per case.

Every observation is taken from outside the job, through handles the harness holds itself:
the launcher's ``Popen._handle``, the CLI handle duplicated from the launcher by the value in the
record (its ``GetProcessId`` checked against the record), the fake CLI's child opened by pid, and
-- only in the cases that query the job -- the job handle duplicated from the launcher. Holding
that job handle keeps KILL_ON_JOB_CLOSE from acting, so the auto-reclaim cases never hold it
(msg-12287 Obj-32-1).
"""

from __future__ import annotations

import ctypes
import json
import os
import secrets
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
LAUNCHER_SRC = HERE / "m9h_launcher.cs"
FAKE_CLI = HERE / "m9h_fake_cli.py"
DEFAULT_CSC = Path(r"C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe")

EXIT_CONFIG = 0xE0D0
EXIT_SPAWN = 0xE0D3
EXIT_EXPIRED = 0xE0D9
EXIT_TERMINATE_FAILED = 0xE0DA

SYNCHRONIZE = 0x00100000
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DUPLICATE_SAME_ACCESS = 0x2
WAIT_OBJECT_0 = 0
WAIT_TIMEOUT = 0x102


def find_csc() -> Path | None:
    env = os.environ.get("M9H_CSC")
    cand = Path(env) if env else DEFAULT_CSC
    return cand if sys.platform == "win32" and cand.is_file() else None


def build_launcher(out_dir: Path, csc: Path | None = None) -> Path:
    csc = csc or find_csc()
    if csc is None:
        raise RuntimeError("csc not found")
    exe = out_dir / "m9h_launcher.exe"
    res = subprocess.run(
        [str(csc), "-nologo", "-platform:x64", f"-out:{exe}", str(LAUNCHER_SRC)],
        capture_output=True,
        text=True,
        check=False,
    )
    if res.returncode != 0 or not exe.is_file():
        raise RuntimeError(f"csc failed rc={res.returncode}: {res.stdout[-2000:]}")
    return exe


def base_python() -> str:
    """The interpreter itself, not the venv redirector (which would add a process in between)."""
    return str(getattr(sys, "_base_executable", sys.executable))


class Win:
    """The kernel32 calls the harness needs (Windows only)."""

    def __init__(self) -> None:
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
        hnd = wintypes.HANDLE
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = hnd
        k.DuplicateHandle.argtypes = [
            hnd,
            hnd,
            hnd,
            ctypes.POINTER(hnd),
            wintypes.DWORD,
            wintypes.BOOL,
            wintypes.DWORD,
        ]
        k.DuplicateHandle.restype = wintypes.BOOL
        k.GetCurrentProcess.restype = hnd
        k.CloseHandle.argtypes = [hnd]
        k.WaitForSingleObject.argtypes = [hnd, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.GetExitCodeProcess.argtypes = [hnd, ctypes.POINTER(wintypes.DWORD)]
        k.GetProcessId.argtypes = [hnd]
        k.GetProcessId.restype = wintypes.DWORD
        k.TerminateProcess.argtypes = [hnd, wintypes.UINT]
        k.QueryInformationJobObject.argtypes = [
            hnd,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        k.QueryInformationJobObject.restype = wintypes.BOOL
        k.IsProcessInJob.argtypes = [hnd, hnd, ctypes.POINTER(wintypes.BOOL)]
        self.k, self.wt = k, wintypes

    def open_process(self, pid: int) -> int:
        h = self.k.OpenProcess(SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not h:
            raise OSError(ctypes.get_last_error(), "OpenProcess")
        return int(h)

    def duplicate_from(self, src_process: int, value: int) -> int:
        out = self.wt.HANDLE()
        if not self.k.DuplicateHandle(
            src_process,
            value,
            self.k.GetCurrentProcess(),
            ctypes.byref(out),
            0,
            False,
            DUPLICATE_SAME_ACCESS,
        ):
            raise OSError(ctypes.get_last_error(), "DuplicateHandle")
        return int(out.value or 0)

    def pid_of(self, h: int) -> int:
        return int(self.k.GetProcessId(h))

    def wait(self, h: int, timeout_s: float) -> bool:
        return bool(self.k.WaitForSingleObject(h, int(timeout_s * 1000)) == WAIT_OBJECT_0)

    def alive(self, h: int) -> bool:
        return bool(self.k.WaitForSingleObject(h, 0) == WAIT_TIMEOUT)

    def exit_code(self, h: int) -> int:
        c = self.wt.DWORD()
        self.k.GetExitCodeProcess(h, ctypes.byref(c))
        return int(c.value)

    def terminate(self, h: int, code: int = 1) -> bool:
        return bool(self.k.TerminateProcess(h, code))

    def job_active(self, job: int) -> int:
        """ActiveProcesses of JOBOBJECT_BASIC_ACCOUNTING_INFORMATION (class 1)."""
        buf = (ctypes.c_ubyte * 48)()
        if not self.k.QueryInformationJobObject(job, 1, buf, 48, None):
            raise OSError(ctypes.get_last_error(), "QueryInformationJobObject")
        return int.from_bytes(bytes(buf[40:44]), "little")

    def in_job(self, proc: int, job: int) -> bool:
        r = self.wt.BOOL()
        if not self.k.IsProcessInJob(proc, job, ctypes.byref(r)):
            raise OSError(ctypes.get_last_error(), "IsProcessInJob")
        return bool(r.value)

    def close(self, h: int) -> None:
        self.k.CloseHandle(h)


@dataclass
class Trial:
    """One fresh directory and one fresh nonce per trial (msg-12283 Obj-30-2)."""

    root: Path
    dir: Path = field(init=False)
    nonce: str = field(init=False)

    def __post_init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="m9h-", dir=self.root))
        self.nonce = secrets.token_hex(16)

    def env(
        self,
        target: str,
        target_args: list[str],
        timeout_ms: int,
        extra: dict[str, str] | None = None,
    ) -> dict[str, str]:
        e = dict(os.environ)
        e.update(
            M9H_DIR=str(self.dir),
            M9H_NONCE=self.nonce,
            M9H_TARGET=target,
            M9H_TARGET_ARGS=subprocess.list2cmdline(target_args),
            M9H_ACK_TIMEOUT_MS=str(timeout_ms),
        )
        e.update(extra or {})
        return e

    def _read_json(self, name: str, timeout_s: float) -> dict[str, Any] | None:
        p = self.dir / name
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            if p.is_file():
                try:
                    d = json.loads(p.read_text(encoding="utf-8"))
                except (OSError, ValueError):
                    d = None
                if isinstance(d, dict) and d.get("nonce") == self.nonce:
                    return d
                return None  # present but not this trial's complete record: refused
            time.sleep(0.005)
        return None

    def read_record(self, timeout_s: float = 10.0) -> dict[str, Any] | None:
        return self._read_json(f"record-{self.nonce}.json", timeout_s)

    def place_ack(self) -> None:
        tmp = self.dir / f"ack-{self.nonce}.tmp"
        tmp.write_text(self.nonce, encoding="utf-8", newline="\n")
        os.replace(tmp, self.dir / f"ack-{self.nonce}")

    def wait_accepted(self, timeout_s: float = 2.0) -> dict[str, Any] | None:
        return self._read_json(f"accepted-{self.nonce}.json", timeout_s)

    def files(self) -> list[str]:
        return sorted(p.name for p in self.dir.iterdir())


def _within(fn: Callable[[], Any], timeout_s: float) -> tuple[bool, Any]:
    """Run a blocking call on a thread; (finished, result)."""
    box: list[Any] = []
    th = threading.Thread(target=lambda: box.append(fn()), daemon=True)
    th.start()
    th.join(timeout_s)
    return (not th.is_alive() and bool(box)), (box[0] if box else None)


def _start(
    exe: Path,
    trial: Trial,
    target: str,
    args: list[str],
    timeout_ms: int,
    extra: dict[str, str] | None = None,
) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [str(exe)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=trial.env(target, args, timeout_ms, extra),
    )


def _fake(*args: str) -> list[str]:
    return ["-I", str(FAKE_CLI), *args]


def _launcher_handle(p: subprocess.Popen[bytes]) -> int:
    return int(p._handle)  # type: ignore[attr-defined]


def _cli_handle(w: Win, p: subprocess.Popen[bytes], rec: dict[str, Any]) -> int:
    h = w.duplicate_from(_launcher_handle(p), int(rec["cli_handle"]))
    if w.pid_of(h) != rec["cli_pid"]:
        w.close(h)
        raise RuntimeError("cli handle identity mismatch")
    return h


def _job_handle(w: Win, p: subprocess.Popen[bytes], rec: dict[str, Any]) -> int:
    return w.duplicate_from(_launcher_handle(p), int(rec["job_handle"]))


def _wait_job_empty(w: Win, job: int, timeout_s: float) -> int:
    end = time.monotonic() + timeout_s
    n = w.job_active(job)
    while n and time.monotonic() < end:
        time.sleep(0.01)
        n = w.job_active(job)
    return n


def _child_pid(trial: Trial, timeout_s: float = 10.0) -> int:
    p = trial.dir / "child-pid"
    end = time.monotonic() + timeout_s
    while time.monotonic() < end:
        if p.is_file():
            return int(p.read_text(encoding="utf-8"))
        time.sleep(0.005)
    raise RuntimeError("child pid not written")


def _finish(p: subprocess.Popen[bytes]) -> None:
    for s in (p.stdin, p.stdout, p.stderr):
        try:
            if s:
                s.close()
        except OSError:
            pass
    if p.poll() is None:
        p.kill()
        p.wait(5)


# ------------------------------------------------- the E0 cases (msg-12285 table + 12287)


def case_normal(exe: Path, root: Path) -> dict[str, Any]:
    """正常に終わる: stdio round trip, EOF, the CLI's exit code, t_job < t_spawn."""
    t = Trial(root)
    p = _start(exe, t, base_python(), _fake("echo", "3"), 10000)
    try:
        rec = t.read_record()
        assert rec is not None
        t.place_ack()
        acc = t.wait_accepted()
        assert p.stdin and p.stdout
        p.stdin.write(b"ping\n")
        p.stdin.flush()
        ok_line, line = _within(p.stdout.readline, 10)
        p.stdin.close()
        t0 = time.monotonic()
        ok_eof, rest = _within(p.stdout.read, 10)
        eof_s = time.monotonic() - t0
        code = p.wait(10)
        return {
            "roundtrip": ok_line and line.replace(b"\r", b"") == b"ping\n",
            "eof": ok_eof and rest == b"",
            "eof_s": round(eof_s, 3),
            "exit_code": code,
            "accepted": acc is not None,
            "job_before_spawn": rec["t_job"] < rec["t_spawn"],
        }
    finally:
        _finish(p)


def case_spawn_fail(exe: Path, root: Path) -> dict[str, Any]:
    """CLI の起動に失敗する: no CLI, explicit failure code, EOF, nothing left behind."""
    t = Trial(root)
    p = _start(exe, t, str(root / "m9h-no-such-cli.exe"), [], 10000)
    try:
        ok, out = _within(lambda: p.communicate(timeout=10), 12)
        return {
            "exit_code": p.returncode,
            "eof": ok and out is not None and out[0] == b"",
            "files_left": t.files(),
        }
    finally:
        _finish(p)


def case_crash(exe: Path, root: Path) -> dict[str, Any]:
    """CLI が異常終了する: job before spawn, abnormal code passed on, EOF, job empty."""
    w = Win()
    t = Trial(root)
    p = _start(exe, t, base_python(), _fake("crash", "7"), 10000)
    job = 0
    try:
        rec = t.read_record()
        assert rec is not None
        job = _job_handle(w, p, rec)  # query handle: this case does not test auto-reclaim
        t.place_ack()
        acc = t.wait_accepted()
        ok, out = _within(lambda: p.communicate(timeout=10), 12)
        return {
            "job_before_spawn": rec["t_job"] < rec["t_spawn"],
            "accepted": acc is not None,
            "exit_code": p.returncode,
            "eof": ok and out is not None and out[0] == b"",
            "job_active_after": _wait_job_empty(w, job, 5),
        }
    finally:
        if job:
            w.close(job)
        _finish(p)


def case_stdin_close(exe: Path, root: Path) -> dict[str, Any]:
    """stdin を閉じる: traffic before the close, EOF reaches the CLI, it exits, job empty."""
    w = Win()
    t = Trial(root)
    p = _start(exe, t, base_python(), _fake("echo", "0"), 10000)
    job = cli = 0
    try:
        rec = t.read_record()
        assert rec is not None
        job = _job_handle(w, p, rec)
        cli = _cli_handle(w, p, rec)
        t.place_ack()
        acc = t.wait_accepted()
        assert p.stdin and p.stdout
        p.stdin.write(b"before-close\n")
        p.stdin.flush()
        ok_line, line = _within(p.stdout.readline, 10)
        p.stdin.close()
        cli_exited = w.wait(cli, 10)
        ok_eof, rest = _within(p.stdout.read, 10)
        code = p.wait(10)
        return {
            "accepted": acc is not None,
            "roundtrip_before_close": ok_line and line.replace(b"\r", b"") == b"before-close\n",
            "cli_exited_on_eof": cli_exited,
            "cli_exit_code": w.exit_code(cli),
            "eof": ok_eof and rest == b"",
            "exit_code": code,
            "job_active_after": _wait_job_empty(w, job, 5),
        }
    finally:
        for h in (job, cli):
            if h:
                w.close(h)
        _finish(p)


def case_launcher_killed(exe: Path, root: Path) -> dict[str, Any]:
    """launcher を強制終了する (Obj-31-2): no job handle held outside; CLI and child end."""
    w = Win()
    t = Trial(root)
    pidfile = str(t.dir / "child-pid")
    p = _start(exe, t, base_python(), _fake("spawnchild", pidfile), 30000)
    cli = child = 0
    try:
        rec = t.read_record()
        assert rec is not None
        cli = _cli_handle(w, p, rec)
        child = w.open_process(_child_pid(t))
        alive_before = w.alive(cli) and w.alive(child)
        w.terminate(_launcher_handle(p), 1)
        p.wait(10)
        return {
            "alive_before": alive_before,
            "job_handle_held_by_harness": False,
            "cli_ended": w.wait(cli, 10),
            "child_ended": w.wait(child, 10),
        }
    finally:
        for h in (cli, child):
            if h:
                w.close(h)
        _finish(p)


def _no_ack(
    exe: Path, root: Path, *, hold_job: bool, extra: dict[str, str] | None = None
) -> dict[str, Any]:
    w = Win()
    t = Trial(root)
    pidfile = str(t.dir / "child-pid")
    p = _start(exe, t, base_python(), _fake("spawnchild", pidfile), 3000, extra)
    job = cli = child = 0
    try:
        rec = t.read_record()
        assert rec is not None
        if hold_job:
            job = _job_handle(w, p, rec)
        cli = _cli_handle(w, p, rec)
        child = w.open_process(_child_pid(t))
        alive_before = w.alive(cli) and w.alive(child)
        code = p.wait(15)
        out: dict[str, Any] = {
            "alive_before": alive_before,
            "launcher_exit_code": code,
            "cli_ended": w.wait(cli, 10),
            "child_ended": w.wait(child, 10),
            "accepted_written": (t.dir / f"accepted-{t.nonce}.json").exists(),
        }
        if hold_job:
            out["job_active_after"] = _wait_job_empty(w, job, 5)
        return out
    finally:
        for h in (job, cli, child):
            if h:
                w.close(h)
        _finish(p)


def case_ack_never(exe: Path, root: Path) -> dict[str, Any]:
    """ack が来ない (Obj-32-1): fixed code, CLI and child ended, seen from outside the job."""
    return _no_ack(exe, root, hold_job=False)


def case_ack_never_job_query(exe: Path, root: Path) -> dict[str, Any]:
    """ack が来ない + job 照会: the explicit stop alone empties the job (harness holds the job)."""
    return _no_ack(exe, root, hold_job=True)


def case_terminate_fails(exe: Path, root: Path) -> dict[str, Any]:
    """TerminateJobObject の失敗を注入: launcher exits on its own; KILL_ON_JOB_CLOSE reclaims."""
    return _no_ack(exe, root, hold_job=False, extra={"M9H_TEST_FAIL_TERMINATE": "1"})


def case_selftest(exe: Path, root: Path) -> dict[str, Any]:
    """The decision loop on an injected clock (msg-12289 + Obj-34-1)."""
    env = dict(os.environ, M9H_SELFTEST="1")
    res = subprocess.run(
        [str(exe)], capture_output=True, text=True, env=env, timeout=30, check=False
    )
    rows: dict[str, Any] = {"rc": res.returncode}
    for line in res.stdout.splitlines():
        name, *kv = line.split()
        rows[name] = dict(x.split("=", 1) for x in kv)
    return rows


E0_CASES: dict[str, Callable[[Path, Path], dict[str, Any]]] = {
    "normal": case_normal,
    "spawn_fail": case_spawn_fail,
    "crash": case_crash,
    "stdin_close": case_stdin_close,
    "launcher_killed": case_launcher_killed,
    "ack_never": case_ack_never,
    "ack_never_job_query": case_ack_never_job_query,
    "terminate_fails": case_terminate_fails,
    "selftest": case_selftest,
}


def main(argv: list[str]) -> int:
    out = Path(argv[1])
    out.mkdir(parents=True, exist_ok=True)
    exe = build_launcher(out)
    for name, fn in E0_CASES.items():
        print(name, json.dumps(fn(exe, out), sort_keys=True), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
