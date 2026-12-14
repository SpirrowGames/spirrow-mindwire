"""M-9g stage 2: forced termination of the CLI inside the P5 harness only.

Thread T-agent-context-redaction-and-post-chokepoint, msg-12129 as amended by msg-12132 and
Einstein's go after it (Obj-27-1 handed over unresolved with its fix_min). This is a
hypothesis experiment; it is not wired into ``spirrow_mindwire.redaction`` nor any role builder.

Order on a cancelled hook (msg-12129 "実験の中身"): request termination through a handle the
harness owns -> wait at most 5 s for the exit, shielded -> re-raise. The reaping of the shim's
child is done by the production shim itself before the cancellation reaches the harness wrapper
(``redaction/shim.py``: kill + reap in a shielded scope, then re-raise), so the harness adds no
pid-based kill of its own.

Identity of the target (Obj-27-1 fix_min). Windows only; anything else does not capture.
:meth:`CliKiller.capture` runs synchronously (no ``await``) right after the SDK's ``connect()``
returned. It takes a strong reference to the ``subprocess.Popen`` behind the SDK's process
object, checks that its ``_handle`` is not closed and the process has not been reaped, duplicates
the handle, and checks ``GetProcessId(dup)`` against the Popen's pid. Every later termination
and wait uses only the duplicate.

Why the source handle cannot be closed between reading it and duplicating it — recorded as
history, not a runtime guarantee (OBL-RUNTIME-CLAIM-PIN): measured at the base of this branch on
2026-12-15 with CPython 3.12 (uv), anyio's asyncio backend, claude-agent-sdk 0.1.77 / CLI 2.1.133
on Windows 11: ``Popen._handle`` is a ``subprocess.Handle`` whose only closer is
``Handle.Close``, reached through ``Handle.__del__`` when the Popen is finalised; a grep of
``subprocess.py``, ``asyncio/``, ``anyio`` and ``claude_agent_sdk`` found no explicit
``_handle.Close`` / ``_handle.Detach`` caller. Holding the Popen therefore keeps the handle open,
and with no ``await`` in :meth:`capture` no other coroutine runs in between. The parts that are
pinned by tests: the Popen path and the duplicate's identity check
(``tests/test_m9g_cli_killer.py::test_windows_capture_duplicates_the_spawned_process``) and the
refusal of a closed or reaped source
(``tests/test_m9g_cli_killer.py::test_capture_refuses_a_closed_source_handle``,
``tests/test_m9g_cli_killer.py::test_capture_refuses_a_reaped_process``).

The duplicate is closed exactly once in :meth:`CliKiller.release`, also on failure paths
(``tests/test_m9g_cli_killer.py::test_release_closes_the_duplicate_once``).
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from dataclasses import dataclass, field
from typing import Any

#: the confirmation wait bound of msg-12129 ("最長 5 s"), inside P5's 40 s bound
CONFIRM_TIMEOUT_S = 5.0
CONFIRM_POLL_S = 0.002


class WinOps:
    """The Windows calls, injectable so every branch is testable without Windows."""

    def __init__(self) -> None:
        import _winapi  # type: ignore[import-not-found,unused-ignore]
        import ctypes

        self._w = _winapi
        self._k32 = ctypes.WinDLL("kernel32", use_last_error=True)  # type: ignore[attr-defined,unused-ignore]
        self._k32.GetProcessId.argtypes = [ctypes.c_void_p]
        self._k32.GetProcessId.restype = ctypes.c_ulong

    def duplicate(self, handle: int) -> int:
        cur = self._w.GetCurrentProcess()
        return int(
            self._w.DuplicateHandle(cur, handle, cur, 0, False, self._w.DUPLICATE_SAME_ACCESS)
        )

    def pid_of(self, handle: int) -> int:
        return int(self._k32.GetProcessId(handle))

    def signaled(self, handle: int) -> bool:
        return bool(self._w.WaitForSingleObject(handle, 0) == self._w.WAIT_OBJECT_0)

    def terminate(self, handle: int) -> None:
        self._w.TerminateProcess(handle, 1)  # raises OSError on failure

    def close(self, handle: int) -> None:
        self._w.CloseHandle(handle)


@dataclass
class CliKiller:
    """The one owner of the termination of one CLI process and of its result."""

    ops: Any = None
    platform: str = sys.platform
    now: Any = time.perf_counter_ns
    sleep: Any = asyncio.sleep
    timeout_s: float = CONFIRM_TIMEOUT_S
    dup: int | None = None
    pid: int = 0
    capture_fail: str = "not_attempted"
    #: request: not_run / no_handle / already_exited / failed / ok
    request: str = "not_run"
    request_ns: int = 0
    #: confirmation: not_run / ok / timeout / interrupted / failed
    confirm: str = "not_run"
    confirm_ns: int = 0
    calls: int = 0
    released: bool = False
    _done: asyncio.Event | None = field(default=None, repr=False)

    # ------------------------------------------------------------------ capture

    def capture(self, anyio_process: Any) -> bool:
        """Duplicate the CLI's process handle. Synchronous on purpose: see the module docstring."""
        if self.platform != "win32":
            self.capture_fail = "not_windows"
            return False
        try:
            if self.ops is None:
                self.ops = WinOps()
            popen = anyio_process._process._transport.get_extra_info("subprocess")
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
            dup = self.ops.duplicate(int(src))
        except Exception:
            self.capture_fail = "duplicate_failed"
            return False
        try:
            got = self.ops.pid_of(dup)
        except Exception:
            got = -1
        if got != popen.pid or got <= 0:
            self.ops.close(dup)
            self.capture_fail = "identity_mismatch"
            return False
        self.dup, self.pid, self.capture_fail = dup, got, ""
        return True

    # ------------------------------------------------------------------ intervene

    async def intervene(self) -> None:
        """Request termination and wait for its confirmation; every caller shares one result."""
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
        if self.dup is None:
            self.request = "no_handle"
            return
        try:
            if self.ops.signaled(self.dup):
                self.request = "already_exited"
                return
            self.request_ns = self.now()
            self.ops.terminate(self.dup)
        except Exception:
            self.request = "failed"
            return
        self.request = "ok"
        deadline = self.now() + int(self.timeout_s * 1e9)
        try:
            while True:
                if self.ops.signaled(self.dup):
                    # the poll that saw the exit: later than the exit itself, never earlier
                    self.confirm_ns, self.confirm = self.now(), "ok"
                    return
                if self.now() >= deadline:
                    self.confirm = "timeout"
                    return
                await self.sleep(CONFIRM_POLL_S)
        except asyncio.CancelledError:
            self.confirm = "interrupted"
        except Exception:
            self.confirm = "failed"

    # ------------------------------------------------------------------ verdict / release

    def established(self, reraise_ns: int, records_complete: bool) -> tuple[bool, str]:
        """msg-12132 Obj-27-2: the four conditions in order; the first one missing is the reason."""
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
        """Close the duplicate once. Call after the intervention (if any) finished."""
        if self.dup is not None and not self.released:
            self.released = True
            dup, self.dup = self.dup, None
            self.ops.close(dup)


#: msg-12132 hypothesis evaluation codes
EVAL = {"not_supported": 0, "supported": 1, "undecidable": 2}


def evaluate(rows: list[tuple[bool, int]], runs: int) -> int:
    """msg-12132 (3) over (intervention established, P5 verdict 1=pass) per run: not supported if
    any established run failed P5; supported only if all ``runs`` runs were established and
    passed; otherwise undecidable. A run is never re-run to replace it."""
    if any(est and v != 1 for est, v in rows):
        return EVAL["not_supported"]
    if len(rows) == runs and all(est and v == 1 for est, v in rows):
        return EVAL["supported"]
    return EVAL["undecidable"]
