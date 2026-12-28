"""M-9h E1..E5: the session side of the job launcher (Windows only; experiment only).

Thread T-agent-context-redaction-and-post-chokepoint: msg-12281 (E1..E6), msg-12283 (three
references, nonce-bound record), msg-12285 (failure order before the ack), msg-12287
(``accepted-<nonce>``), msg-12289, and Einstein's go msg-12290. Nothing here touches
``spirrow_mindwire.redaction``, a wrapper or a role builder; it plugs into the P5 harness in
place of M-9g's :class:`m9g_cli_killer.CliKiller` and keeps its interface (``capture`` /
``intervene`` / ``established`` / ``release``).

:meth:`JobKiller.capture` runs synchronously right after the SDK's ``connect()`` returned, like
M-9g's. Its order, every step of which can refuse:

1. the launcher: duplicate ``Popen._handle`` (closed / reaped refused) and check its pid;
2. the record ``record-<nonce>.json`` in this trial's directory: complete JSON, this trial's
   nonce, and ``launcher_pid`` equal to ``GetProcessId`` of the launcher duplicate;
3. the job: duplicated from the launcher by the recorded value; it must answer a job query and
   ``IsProcessInJob(launcher, job)`` must hold;
4. the CLI: duplicated from the launcher by the recorded value; ``GetProcessId`` equals
   ``cli_pid`` and ``IsProcessInJob(CLI, job)`` holds (E1);
5. ``ack-<nonce>`` by rename, then ``accepted-<nonce>.json`` with this nonce within 2 s.

Only then does the session take over reclaiming. Any refusal before the ack takes the
msg-12285 order: close the job and CLI duplicates first (so this process is not the holder that
keeps the job alive), place no ack, ``TerminateProcess`` the launcher and wait for it. The
launcher's watchdog and KILL_ON_JOB_CLOSE then stop the job; that is confirmed by the caller
through its own handles, never claimed here. A refusal after the ack (no ``accepted``) takes
the same order and is never an established intervention.

:meth:`JobKiller.intervene` (msg-12281 E3): ``TerminateJobObject`` and success only when both
the CLI's wait returned and the job's ``ActiveProcesses`` is 0, within 5 s, shielded by the
caller. The per-branch behaviour is pinned by ``tests/test_m9h_job_session.py``.
Records carry pids, handle values, the nonce and times only (C-42).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import secrets
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

#: TerminateJobObject exit code used by the session (distinct from the launcher's 0xE0Dx codes)
SESSION_KILL_CODE = 0xE0E1
WAIT_OBJECT_0 = 0x0
WAIT_TIMEOUT = 0x102
CONFIRM_TIMEOUT_S = 5.0
CONFIRM_POLL_S = 0.002
RECORD_TIMEOUT_S = 5.0
ACCEPTED_TIMEOUT_S = 2.0
LAUNCHER_WAIT_S = 5.0

#: capture refusal reasons, in step order (numbers are what the harness emits)
CAPTURE = {
    "": 0,
    "not_attempted": 1,
    "not_windows": 2,
    "no_popen": 3,
    "source_closed": 4,
    "reaped": 5,
    "launcher_dup_failed": 6,
    "launcher_identity": 7,
    "no_record": 8,
    "record_mismatch": 9,
    "job_dup_failed": 10,
    "job_query_failed": 11,
    "launcher_not_in_job": 12,
    "cli_dup_failed": 13,
    "cli_identity": 14,
    "cli_not_in_job": 15,
    "no_accepted": 16,
    "record_malformed": 17,
    "ack_failed": 18,
}


class WinJobOps:
    """The kernel32 calls (Windows only); injectable so every branch is testable elsewhere."""

    def __init__(self) -> None:
        import ctypes
        from ctypes import wintypes

        k = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
        hnd = wintypes.HANDLE
        k.GetCurrentProcess.restype = hnd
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
        k.GetProcessId.argtypes = [hnd]
        k.GetProcessId.restype = wintypes.DWORD
        k.WaitForSingleObject.argtypes = [hnd, wintypes.DWORD]
        k.WaitForSingleObject.restype = wintypes.DWORD
        k.TerminateProcess.argtypes = [hnd, wintypes.UINT]
        k.TerminateProcess.restype = wintypes.BOOL
        k.TerminateJobObject.argtypes = [hnd, wintypes.UINT]
        k.TerminateJobObject.restype = wintypes.BOOL
        k.QueryInformationJobObject.argtypes = [
            hnd,
            ctypes.c_int,
            ctypes.c_void_p,
            wintypes.DWORD,
            ctypes.c_void_p,
        ]
        k.QueryInformationJobObject.restype = wintypes.BOOL
        k.IsProcessInJob.argtypes = [hnd, hnd, ctypes.POINTER(wintypes.BOOL)]
        k.IsProcessInJob.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [hnd]
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = hnd
        self._k, self._wt, self._c = k, wintypes, ctypes

    def open_process(self, pid: int) -> int:
        """SYNCHRONIZE | PROCESS_QUERY_LIMITED_INFORMATION, enough for wait and IsProcessInJob."""
        h = self._k.OpenProcess(0x00100000 | 0x1000, False, pid)
        if not h:
            raise self._err("OpenProcess")
        return int(h)

    def _err(self, what: str) -> OSError:
        return OSError(self._c.get_last_error(), what)

    def duplicate_from(self, src_process: int | None, value: int) -> int:
        """Duplicate ``value`` living in ``src_process`` (None: this process) into this process."""
        cur = self._k.GetCurrentProcess()
        out = self._wt.HANDLE()
        if not self._k.DuplicateHandle(
            cur if src_process is None else src_process,
            value,
            cur,
            self._c.byref(out),
            0,
            False,
            2,  # DUPLICATE_SAME_ACCESS
        ):
            raise self._err("DuplicateHandle")
        return int(out.value or 0)

    def pid_of(self, h: int) -> int:
        return int(self._k.GetProcessId(h))

    def signaled(self, h: int) -> bool:
        """A zero-timeout :meth:`wait`; the three-result decoding lives only in :meth:`wait`."""
        return self.wait(h, 0.0)

    def wait(self, h: int, timeout_s: float) -> bool:
        """WAIT_OBJECT_0 -> True, WAIT_TIMEOUT -> False; any other answer (WAIT_FAILED) raises,
        so a failed wait is never read as a live process."""
        rc = int(self._k.WaitForSingleObject(h, int(timeout_s * 1000))) & 0xFFFFFFFF
        if rc == WAIT_OBJECT_0:
            return True
        if rc == WAIT_TIMEOUT:
            return False
        raise self._err("WaitForSingleObject")

    def terminate_process(self, h: int, code: int) -> None:
        if not self._k.TerminateProcess(h, code):
            raise self._err("TerminateProcess")

    def terminate_job(self, job: int, code: int) -> None:
        if not self._k.TerminateJobObject(job, code):
            raise self._err("TerminateJobObject")

    def job_active(self, job: int) -> int:
        """ActiveProcesses of JOBOBJECT_BASIC_ACCOUNTING_INFORMATION (class 1)."""
        buf = (self._c.c_ubyte * 48)()
        if not self._k.QueryInformationJobObject(job, 1, buf, 48, None):
            raise self._err("QueryInformationJobObject")
        return int.from_bytes(bytes(buf[40:44]), "little")

    def in_job(self, proc: int, job: int) -> bool:
        r = self._wt.BOOL()
        if not self._k.IsProcessInJob(proc, job, self._c.byref(r)):
            raise self._err("IsProcessInJob")
        return bool(r.value)

    def close(self, h: int) -> None:
        self._k.CloseHandle(h)


@dataclass
class LauncherTrial:
    """One fresh directory and one fresh nonce per trial (msg-12283 Obj-30-2)."""

    root: Path
    dir: Path = field(init=False)
    nonce: str = field(init=False)

    def __post_init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="m9h-", dir=self.root))
        self.nonce = secrets.token_hex(16)

    def env(self, target: str, timeout_ms: int = 10000, **extra: str) -> dict[str, str]:
        """What the SDK passes to the launcher through ``ClaudeAgentOptions.env``."""
        return {
            "M9H_DIR": str(self.dir),
            "M9H_NONCE": self.nonce,
            "M9H_TARGET": target,
            "M9H_ACK_TIMEOUT_MS": str(timeout_ms),
            **extra,
        }

    def read(self, name: str) -> dict[str, Any] | None:
        """A complete JSON object carrying this trial's nonce, or None (refused / not there)."""
        p = self.dir / name
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        return d if isinstance(d, dict) and d.get("nonce") == self.nonce else None

    def exists(self, name: str) -> bool:
        return (self.dir / name).is_file()

    def place_ack(self) -> None:
        tmp = self.dir / f"ack-{self.nonce}.tmp"
        tmp.write_text(self.nonce, encoding="utf-8", newline="\n")
        os.replace(tmp, self.dir / f"ack-{self.nonce}")


@dataclass
class JobKiller:
    """Owner of the three references (launcher, CLI, job) of one session, and of its result."""

    trial: LauncherTrial
    ops: Any = None
    platform: str = sys.platform
    now: Any = time.perf_counter_ns
    sync_sleep: Any = time.sleep
    sleep: Any = asyncio.sleep
    timeout_s: float = CONFIRM_TIMEOUT_S
    record_timeout_s: float = RECORD_TIMEOUT_S
    accepted_timeout_s: float = ACCEPTED_TIMEOUT_S
    #: E5 only: refuse at this capture step as if it had failed ("job_query", "cli_dup", ...)
    inject: str = ""
    launcher: int | None = None
    job: int | None = None
    cli: int | None = None
    launcher_pid: int = 0
    cli_pid: int = 0
    record: dict[str, Any] = field(default_factory=dict)
    capture_fail: str = "not_attempted"
    #: E1 observations
    job_before_spawn: bool = False
    cli_in_job: bool = False
    launcher_in_job: bool = False
    launcher_parent_is_self: bool = False
    launcher_is_launcher_exe: bool = False
    cli_parent_is_launcher: bool = False
    acked: bool = False
    accepted: bool = False
    #: abort (failure before the take-over): not_run / ok / terminate_failed / wait_timeout /
    #: wait_failed
    abort: str = "not_run"
    request: str = "not_run"
    request_ns: int = 0
    confirm: str = "not_run"
    confirm_ns: int = 0
    cli_exit_seen: bool = False
    job_active_after: int = -1
    calls: int = 0
    released: bool = False
    _done: asyncio.Event | None = field(default=None, repr=False)

    # ------------------------------------------------------------------ capture

    def _fail(self, reason: str) -> bool:
        self.capture_fail = reason
        self._abort()
        return False

    def _abort(self) -> None:
        """msg-12285 order: own job / CLI duplicates first, no ack, stop the launcher, wait."""
        for name in ("job", "cli"):
            h = getattr(self, name)
            if h is not None:
                setattr(self, name, None)
                self.ops.close(h)
        if self.launcher is None:
            return
        try:
            self.ops.terminate_process(self.launcher, SESSION_KILL_CODE)
        except Exception:
            try:
                gone = self.ops.signaled(self.launcher)
            except Exception:
                gone = False
            if not gone:
                self.abort = "terminate_failed"
                return
        try:
            done = self.ops.wait(self.launcher, LAUNCHER_WAIT_S)
        except Exception:
            self.abort = "wait_failed"
            return
        self.abort = "ok" if done else "wait_timeout"

    def _poll(self, fn: Any, timeout_s: float) -> Any:
        end = self.now() + int(timeout_s * 1e9)
        while True:
            got = fn()
            # The deadline is checked on the observation's completion time BEFORE accepting it,
            # so a first success observed after the deadline is not a success.
            if self.now() > end:
                return None
            if got is not None:
                return got
            self.sync_sleep(0.005)

    def capture(self, anyio_process: Any) -> bool:
        if self.platform != "win32":
            self.capture_fail = "not_windows"
            return False
        if self.ops is None:
            self.ops = WinJobOps()
        # 1. the launcher (as M-9g: the strong Popen reference keeps _handle open)
        try:
            popen = anyio_process._process._transport.get_extra_info("subprocess")
        except Exception:
            popen = None
        if not isinstance(popen, subprocess.Popen):
            self.capture_fail = "no_popen"
            return False
        src = getattr(popen, "_handle", None)
        if src is None or getattr(src, "closed", True):
            self.capture_fail = "source_closed"
            return False
        if popen.returncode is not None:
            self.capture_fail = "reaped"
            return False
        try:
            self.launcher = self.ops.duplicate_from(None, int(src))
        except Exception:
            self.capture_fail = "launcher_dup_failed"
            return False
        self.launcher_pid = self.ops.pid_of(self.launcher)
        if self.launcher_pid != popen.pid or self.launcher_pid <= 0:
            return self._fail("launcher_identity")
        return self.capture_from_launcher()

    def capture_from_launcher(self) -> bool:
        """Steps 2..5 with ``self.launcher`` held (also the E0-style entry for tests)."""
        t = self.trial
        rec = self._poll(lambda: t.read(f"record-{t.nonce}.json"), self.record_timeout_s)
        if rec is None:
            return self._fail("no_record")
        self.record = rec
        if rec.get("launcher_pid") != self.launcher_pid or self.inject == "record":
            return self._fail("record_mismatch")
        # Every field used below is validated BEFORE any duplicate is acquired, so a malformed
        # record cannot raise past the ordered abort (PR-gate #708 obj 2).
        fields = ("job_handle", "cli_handle", "cli_pid", "t_job", "t_spawn")
        if any(type(rec.get(f)) is not int for f in fields):
            return self._fail("record_malformed")
        try:
            if self.inject == "job_dup":
                raise OSError("injected")
            self.job = self.ops.duplicate_from(self.launcher, int(rec["job_handle"]))
        except Exception:
            return self._fail("job_dup_failed")
        try:
            if self.inject == "job_query":
                raise OSError("injected")
            self.ops.job_active(self.job)
        except Exception:
            return self._fail("job_query_failed")
        try:
            self.launcher_in_job = self.ops.in_job(self.launcher, self.job)
        except Exception:
            self.launcher_in_job = False
        if not self.launcher_in_job:
            return self._fail("launcher_not_in_job")
        try:
            if self.inject == "cli_dup":
                raise OSError("injected")
            self.cli = self.ops.duplicate_from(self.launcher, int(rec["cli_handle"]))
        except Exception:
            return self._fail("cli_dup_failed")
        self.cli_pid = self.ops.pid_of(self.cli)
        if self.cli_pid != rec.get("cli_pid") or self.cli_pid <= 0:
            return self._fail("cli_identity")
        try:
            self.cli_in_job = self.ops.in_job(self.cli, self.job)
        except Exception:
            self.cli_in_job = False
        if not self.cli_in_job or self.inject == "cli_in_job":
            self.cli_in_job = False
            return self._fail("cli_not_in_job")
        self.job_before_spawn = rec["t_job"] < rec["t_spawn"]
        self._observe_tree()
        if self.inject != "no_ack":
            try:
                if self.inject == "ack":
                    raise OSError("injected")
                t.place_ack()
            except Exception:
                return self._fail("ack_failed")
            self.acked = True
        acc = self._poll(lambda: t.read(f"accepted-{t.nonce}.json"), self.accepted_timeout_s)
        if acc is None:
            return self._fail("no_accepted")
        self.accepted = True
        self.capture_fail = ""
        return True

    def _observe_tree(self) -> None:
        """E1: the SDK started the launcher directly (no cmd.exe in between) and the CLI is the
        launcher's own child. Booleans only (C-42); left False when psutil cannot tell."""
        try:
            import psutil

            lp = psutil.Process(self.launcher_pid)
            cp = psutil.Process(self.cli_pid)
            self.launcher_parent_is_self = lp.ppid() == os.getpid()
            self.launcher_is_launcher_exe = lp.name().lower() == "m9h_launcher.exe"
            self.cli_parent_is_launcher = cp.ppid() == self.launcher_pid
        except Exception:
            pass

    # ------------------------------------------------------------------ intervene

    async def intervene(self) -> None:
        """Terminate the job and confirm; every caller shares one result (as M-9g)."""
        self.calls += 1
        if self._done is not None:
            await self._done.wait()
            return
        self._done = asyncio.Event()
        try:
            await self._run()
        finally:
            self._done.set()

    async def _run(self) -> None:
        if self.job is None or self.cli is None:
            self.request = "no_handle"
            return
        try:
            if self.ops.signaled(self.cli):
                self.request = "already_exited"
                return
            self.request_ns = self.now()
            self.ops.terminate_job(self.job, SESSION_KILL_CODE)
        except Exception:
            self.request = "failed"
            return
        self.request = "ok"
        deadline = self.now() + int(self.timeout_s * 1e9)
        try:
            while True:
                exited = self.ops.signaled(self.cli)
                active = self.ops.job_active(self.job)
                observed_ns = self.now()
                self.cli_exit_seen, self.job_active_after = exited, active
                # Deadline first: an empty job first observed after the deadline is a timeout.
                if observed_ns > deadline:
                    self.confirm = "timeout"
                    return
                if exited and active == 0:
                    self.confirm_ns, self.confirm = observed_ns, "ok"
                    return
                if observed_ns >= deadline:
                    self.confirm = "timeout"
                    return
                await self.sleep(CONFIRM_POLL_S)
        except asyncio.CancelledError:
            self.confirm = "interrupted"
        except Exception:
            self.confirm = "failed"

    # ------------------------------------------------------------------ verdict / release

    def established(self, reraise_ns: int, records_complete: bool) -> tuple[bool, str]:
        """As M-9g (msg-12132 Obj-27-2), with ``accepted`` part of the capture (msg-12287)."""
        if self.capture_fail:
            return False, f"capture:{self.capture_fail}"
        if self.request != "ok":
            return False, f"request:{self.request}"
        if self.confirm != "ok":
            return False, f"confirm:{self.confirm}"
        if not (reraise_ns and self.confirm_ns < reraise_ns):
            return False, "confirm_not_before_reraise"
        if not records_complete:
            return False, "records_missing"
        return True, "ok"

    def release(self) -> None:
        """Close each held duplicate exactly once, also on failure paths."""
        if self.released:
            return
        self.released = True
        for name in ("cli", "job", "launcher"):
            h = getattr(self, name)
            if h is not None:
                setattr(self, name, None)
                with contextlib.suppress(Exception):
                    self.ops.close(h)
