"""The in-process PostToolUse callback that runs the redaction body as a child process.

Design: msg-11017 §2 as replaced by msg-11019 §1 and extended by msg-11021 §1 (thread
``T-agent-context-redaction-and-post-chokepoint``).

- Registered in-process through ``HookMatcher`` (the path msg-8779 measured). The body runs as a
  child process started from a fixed argv (:func:`production_body_argv`), never built from
  runtime input.
- The child gets the hook input on a stdin pipe, answers on a stdout pipe, and its stderr goes
  to ``DEVNULL`` from launch. Its env is cut down to what the interpreter needs to start, and its
  cwd is a fresh empty directory. Nothing is written to a file (C-8').
- The child's stdout passes only if it matches the stop table or the replacement table
  (:func:`classify`); anything else, a non-zero exit, a timeout, or any exception in the shim
  becomes the fixed ``{"continue": false, "stopReason": "internal_error"}``. No exception text,
  type or traceback leaves the shim, so the SDK's ``str(e)`` error response
  (``claude_agent_sdk/_internal/query.py:489-498``) is never reached from here.
- On timeout and on cancellation the child is killed and reaped inside a shielded scope before
  the shim returns or re-raises.
- No diagnostic output of any kind (C-36).

Pins: ``tests/test_redaction_shim.py`` (S0, S3a-S3d, S3f and the classify table).
"""

from __future__ import annotations

import contextlib
import enum
import json
import os
import sys
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from subprocess import DEVNULL, PIPE
from typing import Any

import anyio
from anyio.abc import Process

from spirrow_mindwire.redaction.shape import (
    STOP_INTERNAL_ERROR,
    STOP_REASONS,
    same_shape,
    stop_output,
)

#: ``HookMatcher.timeout`` for the redaction callback (seconds).
HOOK_MATCHER_TIMEOUT_S = 30.0
#: The shim's own deadline for the child; kept below :data:`HOOK_MATCHER_TIMEOUT_S` with room
#: for kill + reap (msg-11017 §2 "時間切れ").
SHIM_TIMEOUT_S = 20.0
#: Upper bound on the child's stdout; more is treated as malformed.
MAX_CHILD_STDOUT = 64 * 1024 * 1024

#: The production body module (msg-11021 §1 table, 本番 row).
BODY_MODULE = "spirrow_mindwire.redaction.body"
#: The M-9e measurement body (every string leaf replaced); sandbox only (msg-11905 §1).
MEASUREMENT_BODY_MODULE = "spirrow_mindwire.redaction.body_measure"

#: Env keys passed through to the child, when present. Nothing else (no credentials).
_ENV_KEEP = ("PATH", "SYSTEMROOT", "SystemRoot", "WINDIR", "COMSPEC", "PATHEXT", "TEMP", "TMP")

HookCallback = Callable[[Any, "str | None", Any], Awaitable[dict[str, Any]]]


class Verdict(enum.IntEnum):
    """Classification of a child's stdout (msg-10429 §2; numbers are what a log may record)."""

    SHAPE_MISMATCH = 1
    INTERNAL_ERROR = 2
    REPLACEMENT = 3
    OTHER = 4
    UNPARSEABLE = 5


def production_body_argv() -> tuple[str, ...]:
    """``[sys.executable, "-I", "-m", BODY_MODULE]`` — fixed, not derived from any input."""
    return (sys.executable, "-I", "-m", BODY_MODULE)


def measurement_body_argv() -> tuple[str, ...]:
    """The M-9e measurement body's argv; for the sandbox harness, never a role builder."""
    return (sys.executable, "-I", "-m", MEASUREMENT_BODY_MODULE)


def child_env() -> dict[str, str]:
    """The cut-down env for the child: only :data:`_ENV_KEEP` keys that are set."""
    return {k: v for k in _ENV_KEEP if (v := os.environ.get(k)) is not None}


def _is_stop(obj: dict[str, Any]) -> str | None:
    if set(obj) != {"continue", "stopReason"}:
        return None
    if obj["continue"] is not False:
        return None
    reason = obj["stopReason"]
    return reason if isinstance(reason, str) and reason in STOP_REASONS else None


def _is_replacement(obj: dict[str, Any], original: Any) -> bool:
    """The replacement table (msg-10433 §1, fixed to the msg-8779 form).

    Top level: ``hookSpecificOutput`` required, ``continue`` optional and then exactly ``True``.
    ``hookSpecificOutput``: exactly ``hookEventName == "PostToolUse"`` and ``updatedToolOutput``,
    and ``updatedToolOutput`` has the same shape as the original ``tool_response``.
    """
    if not set(obj) <= {"hookSpecificOutput", "continue"} or "hookSpecificOutput" not in obj:
        return False
    if "continue" in obj and obj["continue"] is not True:
        return False
    hso = obj["hookSpecificOutput"]
    if not isinstance(hso, dict) or set(hso) != {"hookEventName", "updatedToolOutput"}:
        return False
    if hso["hookEventName"] != "PostToolUse":
        return False
    return same_shape(original, hso["updatedToolOutput"])


def classify(raw: bytes, original: Any) -> tuple[Verdict, dict[str, Any] | None]:
    """Classify the child's stdout. Returns the verdict and, when it passes, the parsed output."""
    try:
        obj = json.loads(raw)
    except Exception:
        return Verdict.UNPARSEABLE, None
    if not isinstance(obj, dict):
        return Verdict.OTHER, None
    reason = _is_stop(obj)
    if reason is not None:
        if reason == STOP_INTERNAL_ERROR:
            return Verdict.INTERNAL_ERROR, obj
        return Verdict.SHAPE_MISMATCH, obj
    if _is_replacement(obj, original):
        return Verdict.REPLACEMENT, obj
    return Verdict.OTHER, None


async def _read_all(proc: Process) -> bytes | None:
    assert proc.stdout is not None
    chunks: list[bytes] = []
    size = 0
    async for chunk in proc.stdout:
        size += len(chunk)
        if size > MAX_CHILD_STDOUT:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


async def run_child(
    argv: Sequence[str], payload: bytes, timeout_s: float
) -> tuple[int, bytes] | None:
    """Run the child once. ``(returncode, stdout)``, or ``None`` on timeout / oversize stdout.

    The child is always killed (if still running) and reaped before this returns or raises,
    including on cancellation.
    """
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as cwd:
        proc = await anyio.open_process(
            list(argv), stdin=PIPE, stdout=PIPE, stderr=DEVNULL, cwd=cwd, env=child_env()
        )
        try:
            with anyio.move_on_after(timeout_s):
                assert proc.stdin is not None
                await proc.stdin.send(payload)
                await proc.stdin.aclose()
                out = await _read_all(proc)
                if out is None:
                    return None
                rc = await proc.wait()
                return rc, out
            return None
        finally:
            with anyio.CancelScope(shield=True):
                if proc.returncode is None:
                    with contextlib.suppress(ProcessLookupError):
                        proc.kill()
                await proc.wait()
                await proc.aclose()


def make_redaction_shim(
    argv: Sequence[str] | None = None, *, timeout_s: float = SHIM_TIMEOUT_S
) -> HookCallback:
    """Build the PostToolUse callback. ``argv`` defaults to :func:`production_body_argv`.

    The sandbox passes ``[sys.executable, "-I", <absolute path>]`` for its fault bodies
    (msg-11021 §1 table).
    """
    body_argv = tuple(argv) if argv is not None else production_body_argv()
    cancelled = anyio.get_cancelled_exc_class

    async def redaction_shim(
        input_data: Any, _tool_use_id: str | None, _context: Any
    ) -> dict[str, Any]:
        try:
            original = input_data.get("tool_response") if isinstance(input_data, dict) else None
            payload = json.dumps(input_data, ensure_ascii=True).encode("ascii")
            result = await run_child(body_argv, payload, timeout_s)
            if result is None:
                return stop_output(STOP_INTERNAL_ERROR)
            rc, out = result
            if rc != 0:
                return stop_output(STOP_INTERNAL_ERROR)
            verdict, obj = classify(out, original)
            if obj is None or verdict in (Verdict.OTHER, Verdict.UNPARSEABLE):
                return stop_output(STOP_INTERNAL_ERROR)
            return obj
        except BaseException as exc:
            if isinstance(exc, cancelled()):
                raise
            return stop_output(STOP_INTERNAL_ERROR)

    return redaction_shim
