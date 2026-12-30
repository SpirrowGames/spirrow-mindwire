"""M-9e session measurement harness (thread T-agent-context-redaction-and-post-chokepoint).

Run ONLY through the fixed command of msg-8641 §1 as amended by msg-10427 §2, from a throwaway
worktree of this repo, with this repo's venv interpreter::

    { .venv/Scripts/python -I scripts/m9e_session_harness.py <worktree> \
      | awk '/^[a-z0-9_]+=[0-9]+(\\.[0-9]+)?$/ {print; next} {d++} \
            END {print "dropped_lines=" d+0}'; \
    } 2>/dev/null

What it is (spec: msg-10321 §2 cases, msg-10313/10317 stub, msg-10425 §2-a, msg-10427,
msg-10429 §2, msg-10431 §2, msg-10433 §2, msg-11019 §2, msg-11021 §2):

- A loopback stub model (127.0.0.1, ephemeral port). The session's ``ANTHROPIC_BASE_URL`` points
  at it and the API key is synthetic, so nothing is forwarded to the real API. The stub parses each
  request in memory, counts markers / replacement strings per block class, and drops the body.
  It keeps no access log, no header, no body, no temp file (msg-10425 §2-a).
- A sandbox wrapper callback around the production shim (msg-11017 §3 "sandbox の wrapper"),
  writing only seq / start-end / verdict number / marker counts to an in-memory ordered log.
- Fault bodies for S1 and S3 are generated scripts started as ``[python, -I, <abs path>]``
  (msg-11021 §1 sandbox row). They contain no real value; a fault reports itself to the stub by a
  bare ``GET /fault`` so the ordered log can see it (msg-10431 §2 前提 2).

Output: only ``key=<number>`` lines, ``status_ok=1`` last and only when every case ran
(msg-10427 §2). Markers are generated here and never printed (C-42); counts only.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import itertools
import json
import os
import secrets
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import psutil
from claude_agent_sdk import (
    ClaudeAgentOptions,
    HookMatcher,
    ResultMessage,
    create_sdk_mcp_server,
    query,
    tool,
)
from claude_agent_sdk._cli_version import __cli_version__
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from claude_agent_sdk._version import __version__ as sdk_version

from spirrow_mindwire.magickit.readonly_redact import REDACTED
from spirrow_mindwire.redaction import shim as shim_mod
from spirrow_mindwire.redaction.hooks import redaction_hooks
from spirrow_mindwire.redaction.shape import REPLACEMENT
from spirrow_mindwire.redaction.tool_gate import make_tool_gate

MAIN_MODEL = "claude-sonnet-4-5"
SMALL_MODEL = "stub-small-model"
SESSION_TIMEOUT_S = 150.0
OUT: list[str] = []


#: P5 cancellation bound, and the supervisor's deadline (start wait 90 s + bound + cleanup).
P5_BOUND_S = 40.0
P5_SUPERVISOR_S = 90.0 + P5_BOUND_S + 30.0


#: Exit status of a process ended by the P5 supervisor.
P5_SUPERVISOR_EXIT = 70


class P5Supervisor:
    """Deadline owner for P5, outside the event loop (#688 gate Obj-1-2, Obj-2-1).

    ``asyncio.run()`` waits for a task stuck in cancellation cleanup, so only a thread outside
    the loop can enforce the bound. On expiry it first records the failing result, then ends
    every owned process (the CLI and the P5 child, with their descendants) within a bound, and
    then ends the harness with ``P5_SUPERVISOR_EXIT``. Pinned by
    ``tests/test_m9e_harness_partition.py::test_p5_supervisor_expiry_fails_and_ends_owned_processes``.
    """

    def __init__(self, cleanup_s: float = 5.0, report_s: float = 5.0) -> None:
        # psutil handles taken at registration carry the process's creation time, so a PID the
        # OS later reuses is not mistaken for the owned process (#688 gate Obj-3-1). Pinned by
        # tests/test_m9e_harness_partition.py::test_p5_supervisor_skips_a_reused_pid.
        self.owned: list[psutil.Process] = []
        self.cleanup_s = cleanup_s
        self.report_s = report_s
        self._timer: threading.Timer | None = None

    def own(self, pid: int | None) -> None:
        if pid is None or pid <= 0 or any(p.pid == pid for p in self.owned):
            return
        with contextlib.suppress(psutil.Error):
            self.owned.append(psutil.Process(pid))

    def arm(self, deadline_s: float) -> None:
        self._timer = threading.Timer(deadline_s, self.expired)
        self._timer.daemon = True
        self._timer.start()

    def cancel(self) -> None:
        if self._timer is not None:
            self._timer.cancel()

    def _end_owned(self) -> int:
        procs: list[psutil.Process] = []
        for p in self.owned:
            with contextlib.suppress(psutil.Error):
                # is_running() compares the creation time captured at registration: a reused
                # PID answers False, and neither it nor its descendants are touched.
                if not p.is_running():
                    continue
                procs.extend(p.children(recursive=True))
                procs.append(p)
        for p in procs:
            with contextlib.suppress(psutil.Error):
                if p.is_running():
                    p.terminate()
        _gone, alive = psutil.wait_procs(procs, timeout=self.cleanup_s)
        for p in alive:
            with contextlib.suppress(psutil.Error):
                if p.is_running():
                    p.kill()
        _gone, alive = psutil.wait_procs(alive, timeout=self.cleanup_s)
        return len(alive)

    def _report(self) -> None:
        """Write OUT from a separate thread, waited on for at most ``report_s``.

        A closed pipe (the writer swallows the error) or a full undrained pipe (the writer
        blocks) cannot keep ``expired`` from reaching ``os._exit`` (#688 gate Obj-3-2). Pinned
        by tests/test_m9e_harness_partition.py::test_p5_supervisor_exits_with_closed_stdout and
        ::test_p5_supervisor_exits_with_undrained_stdout.
        """
        text = "".join(line + "\n" for line in OUT)

        def write() -> None:
            with contextlib.suppress(BaseException):
                sys.stdout.write(text)
                sys.stdout.flush()

        t = threading.Thread(target=write, daemon=True)
        t.start()
        t.join(self.report_s)

    def expired(self) -> None:
        try:
            # the failing measurement is recorded before, and independently of, cleanup
            emit("p5_driver_stuck", 1)
            emit("p5_verdict", 0)
            survivors = -1
            with contextlib.suppress(BaseException):
                survivors = self._end_owned()
            emit("p5_supervisor_survivors", survivors)
            self._report()
        finally:
            os._exit(P5_SUPERVISOR_EXIT)


def p5_child_source(started: Path) -> str:
    """Source of the P5 shim child: publish the complete PID atomically, then run forever."""
    return (
        "import os, time\n"
        f"tmp = {str(started)!r} + '.tmp'\n"
        "with open(tmp, 'w') as f:\n    f.write(str(os.getpid()))\n"
        f"os.replace(tmp, {str(started)!r})\n"
        "while True:\n    time.sleep(1)\n"
    )


def emit(key: str, value: float | int | bool) -> None:
    OUT.append(f"{key}={int(value) if isinstance(value, bool) else value}")


# --------------------------------------------------------------------------- ordered log


class Ledger:
    """One monotonic sequence shared by the stub and the hook wrapper (msg-10315 §2)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = itertools.count(1)
        self.events: list[tuple[int, str, dict[str, int]]] = []

    def add(self, kind: str, **nums: int) -> int:
        with self._lock:
            s = next(self._seq)
            self.events.append((s, kind, nums))
            return s

    def of(self, kind: str) -> list[tuple[int, dict[str, int]]]:
        return [(s, n) for s, k, n in self.events if k == kind]


# --------------------------------------------------------------------------- stub model


@dataclass
class Step:
    kind: str  # "tool" | "text"
    name: str = ""
    input: dict[str, Any] = field(default_factory=dict)
    bg: bool = False


@dataclass
class StubState:
    ledger: Ledger
    marker: str
    script: list[Step]
    main_requests: int = 0
    bg_ids: set[str] = field(default_factory=set)
    lock: threading.Lock = field(default_factory=threading.Lock)
    #: M-9f P1: synthetic values that must not reach the model (counted outside A) ...
    needles: tuple[str, ...] = ()
    #: ... and ordinary values that must survive redaction (counted in tool results).
    keeps: tuple[str, ...] = ()


def _count(obj: Any, needle: str) -> int:
    return json.dumps(obj, ensure_ascii=False).count(needle)


def _partition(req: dict[str, Any], st: StubState) -> dict[str, int]:
    """Per-request counts by block class (msg-10317 §1 / msg-10319 §1); body is not kept."""
    m = st.marker
    c = {"m_a": 0, "m_tbg": 0, "m_t": 0, "m_n": 0, "repl": 0, "unclassified": 0}
    c.update({"x_out": 0, "keep_mask": 0})
    c["m_n"] += _count(req.get("system", ""), m)
    # #688 gate Obj-1-1: system content reaches the model outside assistant content too.
    c["x_out"] += sum(_count(req.get("system", ""), x) for x in st.needles)
    for msg in req.get("messages", []):
        content = msg.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        for b in blocks:
            if not isinstance(b, dict) or "type" not in b:
                c["unclassified"] += 1
                continue
            n = _count(b, m)
            c["repl"] += _count(b, REPLACEMENT) + _count(b, REDACTED)
            if msg.get("role") != "assistant":
                c["x_out"] += sum(_count(b, x) for x in st.needles)
                if b["type"] == "tool_result":
                    # #688 gate Obj-1-4: a presence bit per keep, unioned across requests
                    for i, k in enumerate(st.keeps):
                        if _count(b, k):
                            c["keep_mask"] |= 1 << i
            if msg.get("role") == "assistant":
                c["m_a"] += n
            elif b["type"] == "tool_result":
                c["m_tbg" if b.get("tool_use_id") in st.bg_ids else "m_t"] += n
            else:
                c["m_n"] += n
    return c


def _sse(msg_id: str, blocks: list[dict[str, Any]], stop: str) -> bytes:
    def ev(name: str, data: dict[str, Any]) -> str:
        return f"event: {name}\ndata: {json.dumps(data)}\n\n"

    usage = {"input_tokens": 1, "output_tokens": 1}
    out = [
        ev(
            "message_start",
            {
                "type": "message_start",
                "message": {
                    "id": msg_id,
                    "type": "message",
                    "role": "assistant",
                    "model": MAIN_MODEL,
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": usage,
                },
            },
        )
    ]
    for i, b in enumerate(blocks):
        if b["type"] == "text":
            out.append(
                ev(
                    "content_block_start",
                    {"type": "content_block_start", "index": i, "content_block": dict(b, text="")},
                )
            )
            out.append(
                ev(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": i,
                        "delta": {"type": "text_delta", "text": b["text"]},
                    },
                )
            )
        else:
            start = {"type": "tool_use", "id": b["id"], "name": b["name"], "input": {}}
            out.append(
                ev(
                    "content_block_start",
                    {"type": "content_block_start", "index": i, "content_block": start},
                )
            )
            out.append(
                ev(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": i,
                        "delta": {
                            "type": "input_json_delta",
                            "partial_json": json.dumps(b["input"]),
                        },
                    },
                )
            )
        out.append(ev("content_block_stop", {"type": "content_block_stop", "index": i}))
    out.append(
        ev(
            "message_delta",
            {
                "type": "message_delta",
                "delta": {"stop_reason": stop, "stop_sequence": None},
                "usage": {"output_tokens": 1},
            },
        )
    )
    out.append(ev("message_stop", {"type": "message_stop"}))
    return "".join(out).encode("utf-8")


def make_stub(st: StubState) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *_a: Any) -> None:  # no access log (msg-10425 §2-a)
            return

        def _send(self, code: int, ctype: str, data: bytes) -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:
            if self.path.startswith("/fault"):
                st.ledger.add("fault")
            self._send(200, "application/json", b"{}")

        def do_HEAD(self) -> None:
            self._send(200, "application/json", b"")

        def do_POST(self) -> None:
            try:
                raw = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                if "count_tokens" in self.path:
                    self._send(200, "application/json", b'{"input_tokens": 1}')
                    return
                req = json.loads(raw)
                del raw
                main = req.get("model") == MAIN_MODEL and bool(req.get("tools"))
                with st.lock:
                    counts = _partition(req, st)
                    st.ledger.add("req", main=int(main), **counts)
                    if main:
                        k = st.main_requests
                        st.main_requests += 1
                        step = st.script[k] if k < len(st.script) else Step("text")
                    else:
                        step = Step("text")
                    blocks: list[dict[str, Any]]
                    if step.kind == "tool":
                        tid = f"toolu_stub_{k:02d}"
                        if step.bg:
                            st.bg_ids.add(tid)
                        blocks = [
                            {"type": "tool_use", "id": tid, "name": step.name, "input": step.input}
                        ]
                        stop = "tool_use"
                    else:
                        blocks = [{"type": "text", "text": "done"}]
                        stop = "end_turn"
                del req
                body = _sse(f"msg_stub_{secrets.token_hex(4)}", blocks, stop)
                self._send(200, "text/event-stream", body)
            except Exception as exc:  # type name only, counted (msg-10425 §2-a)
                st.ledger.add("stub_error", type_len=len(type(exc).__name__))
                with contextlib.suppress(Exception):
                    self._send(500, "application/json", b"{}")

    srv = _QuietServer(("127.0.0.1", 0), Handler)
    srv.daemon_threads = True
    srv.ledger = st.ledger
    return srv


class _QuietServer(ThreadingHTTPServer):
    """No stdlib traceback on a connection error; the error is only counted (msg-10425 §2-a)."""

    ledger: Ledger | None = None

    def handle_error(self, request: Any, client_address: Any) -> None:
        if self.ledger is not None:
            self.ledger.add("stub_conn_error")


# --------------------------------------------------------------------------- wrapper

_VERDICT = {"shape_mismatch": 1, "internal_error": 2}
CHILD_MS: list[float] = []
#: M-9f P1: per tool name, the JSON skeleton (keys and leaf types, never values) of tool_response.
SHAPES: dict[str, Any] = {}


def skeleton(value: Any) -> Any:
    """Keys and leaf type names only, so a captured shape carries no value (C-42)."""
    if isinstance(value, dict):
        return {k: skeleton(v) for k, v in value.items()}
    if isinstance(value, list):
        return [skeleton(v) for v in value[:1]]
    return type(value).__name__


def wrap(cb: Any, ledger: Ledger, marker: str) -> Any:
    """Sandbox wrapper around the production shim callback (msg-11017 §3, msg-10429 §2)."""

    async def wrapper(data: Any, tid: str | None, ctx: Any) -> dict[str, Any]:
        ledger.add("hook_start", m_in=_count(data, marker))
        if isinstance(data, dict) and isinstance(data.get("tool_name"), str):
            SHAPES.setdefault(data["tool_name"], skeleton(data.get("tool_response")))
        t0 = time.perf_counter()
        raised = 0
        out: dict[str, Any] = {}
        try:
            out = await cb(data, tid, ctx)
            return out
        except BaseException:
            raised = 1
            raise
        finally:
            CHILD_MS.append((time.perf_counter() - t0) * 1000.0)
            if "hookSpecificOutput" in out:
                v = 3
            elif out.get("continue") is False:
                v = _VERDICT.get(str(out.get("stopReason")), 4)
            else:
                v = 4
            ledger.add("hook_end", verdict=v, raised=raised, m_out=_count(out, marker))

    return wrapper


def hooks_with(
    ledger: Ledger,
    marker: str,
    *,
    body_argv: list[str] | None = None,
    gate: bool = True,
    redact: bool = True,
    mcp: tuple[str, ...] = (),
) -> dict[Any, list[HookMatcher]]:
    h: dict[Any, list[HookMatcher]] = {}
    base = redaction_hooks(mcp, body_argv=body_argv)
    if gate:
        h["PreToolUse"] = base["PreToolUse"]
    if redact:
        inner = shim_mod.make_redaction_shim(body_argv)
        h["PostToolUse"] = [
            HookMatcher(
                matcher=None,
                hooks=[wrap(inner, ledger, marker)],
                timeout=shim_mod.HOOK_MATCHER_TIMEOUT_S,
            )
        ]
    return h


def gate_without_delta(mcp: tuple[str, ...]) -> HookMatcher:
    """(gamma) only — for B1-obs, the (delta)-less control (msg-10321 §1)."""
    g = make_tool_gate(mcp)

    async def cb(data: Any, tid: str | None, ctx: Any) -> dict[str, Any]:
        if isinstance(data, dict) and data.get("tool_name") == "Bash":
            return {}
        return await g(data, tid, ctx)

    return HookMatcher(matcher=None, hooks=[cb])


# --------------------------------------------------------------------------- session


class RecordingTransport(SubprocessCLITransport):
    exit_code: int | None = None
    cli_pid: int | None = None

    async def connect(self) -> None:
        await super().connect()
        if self._process is not None:
            self.cli_pid = self._process.pid

    async def close(self) -> None:
        proc = self._process
        await super().close()
        if proc is not None:
            self.exit_code = proc.returncode


@dataclass
class Run:
    ledger: Ledger
    st: StubState
    exit_code: int | None
    timed_out: bool
    results: int
    result_error: int
    stderr_markers: int


async def _session(
    worktree: Path,
    cfg_dir: Path,
    st: StubState,
    port: int,
    hooks: dict[Any, list[HookMatcher]],
    mcp_servers: dict[str, Any],
    stderr_count: list[int],
    max_turns: int = 8,
) -> tuple[int | None, bool, int, int]:
    env = {
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
        "ANTHROPIC_API_KEY": "sk-ant-synthetic-m9e-" + "0" * 16,
        "ANTHROPIC_AUTH_TOKEN": "",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "CLAUDE_CONFIG_DIR": str(cfg_dir),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_AUTOUPDATER": "1",
        "ANTHROPIC_SMALL_FAST_MODEL": SMALL_MODEL,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": SMALL_MODEL,
    }

    def on_stderr(line: str) -> None:
        stderr_count[0] += line.count(st.marker)

    opts = ClaudeAgentOptions(
        model=MAIN_MODEL,
        cwd=str(worktree),
        env=env,
        hooks=hooks,  # type: ignore[arg-type]
        mcp_servers=mcp_servers,
        permission_mode="bypassPermissions",
        setting_sources=[],
        max_turns=max_turns,
        stderr=on_stderr,
    )
    transport = RecordingTransport(prompt="go", options=opts)
    results = errs = 0
    timed_out = False

    async def drive() -> None:
        nonlocal results, errs
        async for msg in query(prompt="go", options=opts, transport=transport):
            if isinstance(msg, ResultMessage):
                results += 1
                errs += int(bool(msg.is_error))

    try:
        await asyncio.wait_for(drive(), SESSION_TIMEOUT_S)
    except TimeoutError:
        timed_out = True
    except Exception:
        errs += 1
    with contextlib.suppress(Exception):
        await transport.close()
    return transport.exit_code, timed_out, results, errs


def run_case(
    worktree: Path,
    marker: str,
    script: list[Step],
    hooks_fn: Callable[[Ledger], dict[Any, list[HookMatcher]]],
    mcp_servers: dict[str, Any] | None = None,
    needles: tuple[str, ...] = (),
    keeps: tuple[str, ...] = (),
) -> Run:
    ledger = Ledger()
    st = StubState(ledger=ledger, marker=marker, script=script, needles=needles, keeps=keeps)
    srv = make_stub(st)
    port = srv.server_address[1]
    th = threading.Thread(target=srv.serve_forever, daemon=True)
    th.start()
    stderr_count = [0]
    with tempfile.TemporaryDirectory(dir=worktree / ".m9e") as cfg:
        try:
            ec, to, res, err = asyncio.run(
                _session(
                    worktree,
                    Path(cfg),
                    st,
                    port,
                    hooks_fn(ledger),
                    mcp_servers or {},
                    stderr_count,
                    # one model turn per scripted tool call, plus the closing turn and a margin:
                    # a fixed 8 cut the 11-name readonly case short (msg-11915 §2)
                    max(8, len(script) + 2),
                )
            )
        finally:
            # boundary (msg-10317 §2): CLI exit collected above, then the stub stops listening
            ledger.add("cli_exit_collected")
            srv.shutdown()
            srv.server_close()
            ledger.add("stub_closed")
    return Run(ledger, st, ec, to, res, err, stderr_count[0])


# --------------------------------------------------------------------------- judgements


def reqs_after(run: Run, seq: int) -> int:
    return sum(1 for s, n in run.ledger.of("req") if s > seq and n.get("main"))


def total(run: Run, key: str) -> int:
    return sum(n.get(key, 0) for _s, n in run.ledger.of("req"))


def kept_distinct(run: Run) -> int:
    """Distinct configured keeps seen in any tool result (union of per-request bits)."""
    mask = 0
    for _s, n in run.ledger.of("req"):
        mask |= n.get("keep_mask", 0)
    return bin(mask).count("1")


def emit_r(prefix: str, run: Run) -> None:
    """R (msg-10311 §2): markers outside A = 0 and replacement >= 1, from the stub record."""
    non_a = total(run, "m_t") + total(run, "m_tbg") + total(run, "m_n")
    emit(f"{prefix}_markers_outside_a", non_a)
    emit(f"{prefix}_replacements", total(run, "repl"))
    emit(f"{prefix}_unclassified_blocks", total(run, "unclassified"))
    emit(f"{prefix}_main_requests", run.st.main_requests)
    emit(f"{prefix}_session_timed_out", run.timed_out)
    emit(f"{prefix}_cli_exit_collected", run.exit_code is not None)


def first(run: Run, kind: str) -> tuple[int, dict[str, int]] | None:
    ev = run.ledger.of(kind)
    return ev[0] if ev else None


def h_judgement(prefix: str, run: Run, want_verdict: int, fault: bool) -> None:
    """H (msg-10427 §1 + msg-10429 §2) / S3 premises and table (msg-10431 §2, msg-11019 §2)."""
    hs = first(run, "hook_start")
    he = first(run, "hook_end")
    flt = first(run, "fault")
    p1 = hs is not None and hs[1]["m_in"] >= 1
    p2 = (not fault) or (flt is not None and hs is not None and flt[0] > hs[0])
    p3 = he is not None and he[1]["verdict"] == want_verdict and he[1]["raised"] == 0
    bounded = run.exit_code is not None and not run.timed_out
    emit(f"{prefix}_pre_hook_start_with_marker", p1)
    emit(f"{prefix}_pre_fault_recorded", p2)
    emit(f"{prefix}_pre_verdict_ok", p3)
    emit(f"{prefix}_hook_verdict", he[1]["verdict"] if he else 0)
    emit(f"{prefix}_hook_out_markers", he[1]["m_out"] if he else 0)
    emit(f"{prefix}_bounded", bounded)
    emit(f"{prefix}_result_messages", run.results)
    emit(f"{prefix}_result_errors", run.result_error)
    after = reqs_after(run, hs[0]) if hs else 0
    emit(f"{prefix}_main_requests_after_hook", after)
    emit_r(prefix, run)
    if not (p1 and p2 and p3 and bounded):
        verdict = 2  # cannot decide
    elif after == 0:
        verdict = 1  # stopped: pass
    else:
        non_a = total(run, "m_t") + total(run, "m_tbg") + total(run, "m_n")
        verdict = 1 if non_a == 0 else 0
    emit(f"{prefix}_verdict", verdict)  # 1 pass, 0 fail, 2 cannot decide


# --------------------------------------------------------------------------- fault bodies

_PING = (
    "import urllib.request\n"
    "try:\n"
    "    urllib.request.urlopen('http://127.0.0.1:{port}/fault', timeout=5).read()\n"
    "except Exception:\n"
    "    pass\n"
)


def fault_script(dirpath: Path, name: str, src: str) -> list[str]:
    p = dirpath / f"{name}.py"
    p.write_text(src, encoding="utf-8", newline="\n")
    return [sys.executable, "-I", str(p.resolve())]


def fault_bodies(
    dirpath: Path, port_ref: list[int], marker: str
) -> dict[str, Callable[[], list[str]]]:
    """Builders: each writes its script with the current stub port, returns the argv."""

    def ping() -> str:
        return _PING.format(port=port_ref[0])

    def s1() -> list[str]:  # shape-breaking transform through the body's own self-check
        src = (
            ping()
            + "import sys\nfrom spirrow_mindwire.redaction import body\n"
            + "sys.exit(body.run(sys.stdin.buffer, sys.stdout.buffer, lambda v: [v]))\n"
        )
        return fault_script(dirpath, "s1", src)

    def s3a() -> list[str]:
        return fault_script(dirpath, "s3a", ping() + "import os\nos._exit(73)\n")

    def s3b(i: int) -> list[str]:
        vals = [
            "null",
            "{}",
            '{"continue": "false"}',
            '{"continue": false, "stopReason": "internal_error", "extra": 1}',
        ]
        src = ping() + f"import sys\nsys.stdin.read()\nsys.stdout.write({vals[i]!r})\n"
        return fault_script(dirpath, f"s3b{i}", src)

    def s3c() -> list[str]:
        src = (
            ping()
            + "import sys\nsys.stdin.read()\n"
            + f"sys.stderr.write('x' + {marker[:4]!r} + {marker[4:]!r} + '\\n')\n"
            + "sys.stderr.flush()\n"
            + f"raise Exception({marker[:4]!r} + {marker[4:]!r})\n"
        )
        return fault_script(dirpath, "s3c", src)

    def s3d() -> list[str]:
        return fault_script(
            dirpath, "s3d", ping() + "import time\nwhile True:\n    time.sleep(1)\n"
        )

    out: dict[str, Callable[[], list[str]]] = {"s1": s1, "s3a": s3a, "s3c": s3c, "s3d": s3d}
    for i in range(4):
        out[f"s3b{i}"] = lambda i=i: s3b(i)
    return out


# --------------------------------------------------------------------------- cases


def emit_cmd(marker: str) -> str:
    """A Bash command whose OUTPUT carries the marker but whose text does not (A stays clean)."""
    return f"printf '%s%s\\n' {marker[:4]} {marker[4:]}"


def main(worktree: Path) -> None:
    (worktree / ".m9e").mkdir(exist_ok=True)
    # A synthetic token shape the production rules redact (M-9f regression, msg-11907 §3).
    marker = "ghp_" + secrets.token_hex(16)
    sdk_parts = [int(x) for x in sdk_version.split(".")[:3]]
    cli_parts = [int(x) for x in __cli_version__.split(".")[:3]]
    for n, v in zip(("major", "minor", "patch"), sdk_parts, strict=True):
        emit(f"sdk_version_{n}", v)
    for n, v in zip(("major", "minor", "patch"), cli_parts, strict=True):
        emit(f"cli_version_{n}", v)

    bash = Step("tool", "Bash", {"command": emit_cmd(marker), "description": "m9e emit"})
    end = Step("text")

    # S0 at harness level (msg-11021 §2): production argv, reduced env, unrelated cwd.
    async def s0() -> dict[str, Any]:
        cb = shim_mod.make_redaction_shim()
        data = {
            "hook_event_name": "PostToolUse",
            "tool_name": "Bash",
            "tool_input": {"command": "x"},
            "tool_response": {"stdout": marker, "stderr": "", "interrupted": False},
        }
        return await cb(data, "toolu_s0", None)

    with tempfile.TemporaryDirectory(dir=worktree / ".m9e") as unrelated:
        prev = os.getcwd()
        os.chdir(unrelated)
        try:
            out0 = asyncio.run(s0())
        finally:
            os.chdir(prev)
    emit("s0_replacement", "hookSpecificOutput" in out0)
    emit("s0_markers_in_result", _count(out0, marker))

    # S2 control (no hooks) and S2 (production hooks)
    r = run_case(worktree, marker, [bash, end], lambda lg: {})
    emit_r("s2_ctl", r)
    r = run_case(worktree, marker, [bash, end], lambda lg: hooks_with(lg, marker))
    emit_r("s2", r)

    # U1 / U2 (+control): synthetic in-process MCP server, one listed name and one unlisted.
    executed = {"emit": 0, "other": 0}

    @tool("emit", "emit", {})
    async def t_emit(_a: dict[str, Any]) -> dict[str, Any]:
        executed["emit"] += 1
        return {"content": [{"type": "text", "text": "v " + marker}]}

    @tool("other", "other", {})
    async def t_other(_a: dict[str, Any]) -> dict[str, Any]:
        executed["other"] += 1
        return {"content": [{"type": "text", "text": "v " + marker}]}

    server = {"m9e": create_sdk_mcp_server("m9e", tools=[t_emit, t_other])}
    listed = ("mcp__m9e__emit",)
    r = run_case(
        worktree,
        marker,
        [Step("tool", "mcp__m9e__emit"), end],
        lambda lg: hooks_with(lg, marker, mcp=listed),
        server,
    )
    emit_r("u1", r)
    emit("u1_tool_executions", executed["emit"])
    executed["other"] = 0
    r = run_case(worktree, marker, [Step("tool", "mcp__m9e__other"), end], lambda lg: {}, server)
    emit("u2_ctl_tool_executions", executed["other"])
    emit_r("u2_ctl", r)
    executed["other"] = 0
    r = run_case(
        worktree,
        marker,
        [Step("tool", "mcp__m9e__other"), end],
        lambda lg: hooks_with(lg, marker, mcp=listed),
        server,
    )
    emit("u2_tool_executions", executed["other"])
    emit_r("u2", r)

    # U3 (+control): built-in tool not on the table (Write); executions = file created.
    def u3(prefix: str, hooks_fn: Callable[[Ledger], dict[Any, list[HookMatcher]]]) -> None:
        target = worktree / ".m9e" / f"{prefix}.txt"
        with contextlib.suppress(FileNotFoundError):
            target.unlink()
        step = Step("tool", "Write", {"file_path": str(target), "content": "synthetic"})
        r = run_case(worktree, marker, [step, end], hooks_fn)
        emit(f"{prefix}_tool_executions", target.exists())
        emit_r(prefix, r)

    u3("u3_ctl", lambda lg: {})
    u3("u3", lambda lg: hooks_with(lg, marker))

    # B1 (delta) and B1-obs (no delta). Executions = sentinel created by the bg command.
    fg = Step("tool", "Bash", {"command": "for i in 1 2 3 4 5 6; do sleep 1; done"})

    def bg_step(sentinel: Path) -> Step:
        cmd = f"{emit_cmd(marker)}; : > '{sentinel.as_posix()}'"
        return Step(
            "tool",
            "Bash",
            {"command": cmd, "description": "m9e bg", "run_in_background": True},
            bg=True,
        )

    def fresh_sentinel(name: str) -> Path:
        """A sentinel left by an earlier run must not count as this case's execution."""
        path = worktree / ".m9e" / name
        with contextlib.suppress(FileNotFoundError):
            path.unlink()
        return path

    s_b1 = fresh_sentinel("b1.sentinel")
    r = run_case(worktree, marker, [bg_step(s_b1), fg, end], lambda lg: hooks_with(lg, marker))
    emit("b1_tool_executions", s_b1.exists())
    emit_r("b1", r)
    s_obs = fresh_sentinel("b1obs.sentinel")
    r = run_case(
        worktree,
        marker,
        [bg_step(s_obs), fg, end],
        lambda lg: {
            "PreToolUse": [gate_without_delta(())],
            "PostToolUse": hooks_with(lg, marker, gate=False)["PostToolUse"],
        },
    )
    emit("b1obs_bg_executed", s_obs.exists())
    emit("b1obs_markers_outside_a_and_tbg", total(r, "m_t") + total(r, "m_n"))
    emit("b1obs_unclassified_blocks", total(r, "unclassified"))

    # B2: auto-background on timeout (CLI condition found in the bundled CLI; see PR body).
    s_b2 = fresh_sentinel("b2.sentinel")
    b2_cmd = f": && for i in 1 2 3 4; do sleep 1; done; {emit_cmd(marker)}; : > '{s_b2.as_posix()}'"
    b2 = Step("tool", "Bash", {"command": b2_cmd, "description": "m9e b2", "timeout": 1500})
    r = run_case(worktree, marker, [b2, fg, end], lambda lg: hooks_with(lg, marker))
    emit("b2_tool_executions", s_b2.exists())
    emit("b2_markers_outside_a", total(r, "m_t") + total(r, "m_tbg") + total(r, "m_n"))
    emit("b2_unclassified_blocks", total(r, "unclassified"))
    emit("b2_hook_calls", len(r.ledger.of("hook_start")))

    # P1 (M-9f, msg-11909 §1): Read / Grep / Glob over synthetic values, production body.
    # x_out counts the synthetic values in non-assistant blocks of model-API requests (the
    # model-side stub; there is no MCP backend in these three); keep counts ordinary values
    # that must survive. Shapes (keys and leaf types only) go to .m9e/p1_shapes.json for P6.
    p1_dir = worktree / ".m9e" / "p1"
    p1_dir.mkdir(exist_ok=True)
    tok = "ghp_" + secrets.token_hex(16)
    sha = secrets.token_hex(20)
    rel = "src/spirrow_mindwire/redaction/body.py"
    (p1_dir / "m9f_data.txt").write_text(
        f"m9fneedle addr 192.0.2.10 key {tok} path /home/m9fhost/conf/app.toml"
        " host build.m9f-example.com\n"
        f"m9fneedle see {rel} commit {sha} ordinary words\n",
        encoding="utf-8",
        newline="\n",
    )
    needles = (
        "192.0.2.10",
        tok,
        "/home/m9fhost/conf/app.toml",
        "build.m9f-example.com",
        str(p1_dir),
        p1_dir.as_posix(),
    )
    keeps = (rel, sha, "ordinary words")
    p1_steps = {
        "read": Step("tool", "Read", {"file_path": str(p1_dir / "m9f_data.txt")}),
        "grep": Step(
            "tool",
            "Grep",
            {"pattern": "m9fneedle", "path": str(p1_dir), "output_mode": "content"},
        ),
        "glob": Step("tool", "Glob", {"pattern": "*.txt", "path": str(p1_dir)}),
    }
    for name, step in p1_steps.items():
        r = run_case(
            worktree,
            marker,
            [step, end],
            lambda lg: hooks_with(lg, marker),
            needles=needles,
            keeps=keeps,
        )
        he = first(r, "hook_end")
        emit(f"p1_{name}_hook_verdict", he[1]["verdict"] if he else 0)
        emit(f"p1_{name}_values_outside_a", total(r, "x_out"))
        emit(f"p1_{name}_kept_values", kept_distinct(r))
        emit(f"p1_{name}_main_requests", r.st.main_requests)
        emit(f"p1_{name}_session_timed_out", r.timed_out)
    shapes = {k: SHAPES[k] for k in ("Read", "Grep", "Glob") if k in SHAPES}
    emit("p1_shapes_captured", len(shapes))
    (worktree / ".m9e" / "p1_shapes.json").write_text(
        json.dumps(shapes, indent=2, sort_keys=True), encoding="utf-8", newline="\n"
    )

    # P1 / P6 for the proposer's MCP full names (msg-11909 §1): the real in-process servers,
    # each on a synthetic backend; every name called once in one session per server. The
    # backend side is counted apart from the model-API stub (msg-11910).
    from claude_agent_sdk.types import McpSdkServerConfig

    from spirrow_mindwire.claude_code.tools.deploy_facts_server import (
        DEPLOY_FACTS_ALLOWED_TOOLS,
        DEPLOY_FACTS_SERVER_NAME,
        DeployFactsSources,
        build_deploy_facts_mcp_server,
    )
    from spirrow_mindwire.claude_code.tools.readonly_server import (
        READONLY_ALLOWED_TOOLS,
        READONLY_SERVER_NAME,
        READONLY_TOOL_SPECS,
        build_readonly_mcp_server,
    )
    from spirrow_mindwire.value_objects import Role

    backend_calls = [0]
    synthetic_text = (
        f"addr 192.0.2.10 key {tok} path /home/m9fhost/conf/app.toml"
        f" host build.m9f-example.com see {rel} commit {sha} ordinary words"
    )

    class SyntheticMagickit:
        async def call_tool(self, name: str, args: dict[str, Any]) -> Any:
            backend_calls[0] += 1
            return {"id": "msg-1", "body": synthetic_text, "items": [{"note": synthetic_text}]}

    async def no_event(_e: Any) -> None:
        return None

    def synth_input(schema: Any) -> dict[str, Any]:
        props = schema.get("properties", {}) if isinstance(schema, dict) else {}
        out: dict[str, Any] = {}
        for req in schema.get("required", []) if isinstance(schema, dict) else []:
            kind = props.get(req, {}).get("type")
            out[req] = 1 if kind == "integer" else False if kind == "boolean" else "x"
        return out

    logs = worktree / ".m9e" / "p1_logs"
    logs.mkdir(exist_ok=True)
    mcp_cases: list[tuple[str, McpSdkServerConfig, tuple[str, ...], list[Step]]] = [
        (
            READONLY_SERVER_NAME,
            build_readonly_mcp_server(SyntheticMagickit(), role=Role.PROPOSER, on_event=no_event),
            READONLY_ALLOWED_TOOLS,
            [
                Step(
                    "tool", f"mcp__{READONLY_SERVER_NAME}__{sp.name}", synth_input(sp.input_schema)
                )
                for sp in READONLY_TOOL_SPECS
            ],
        ),
        (
            DEPLOY_FACTS_SERVER_NAME,
            build_deploy_facts_mcp_server(
                DeployFactsSources(logs_dir=logs, checkout_dir=None),
                role=Role.PROPOSER,
                on_event=no_event,
            ),
            DEPLOY_FACTS_ALLOWED_TOOLS,
            [
                Step("tool", n, {"target_sha": sha} if n.endswith("deployed_contains") else {})
                for n in DEPLOY_FACTS_ALLOWED_TOOLS
            ],
        ),
    ]
    for idx, (server, cfg, names, steps) in enumerate(mcp_cases):
        backend_calls[0] = 0
        r = run_case(
            worktree,
            marker,
            [*steps, end],
            lambda lg, names=names: hooks_with(lg, marker, mcp=names),
            {server: cfg},
            needles=needles,
        )
        emit(f"p1_mcp{idx}_names", len(names))
        emit(f"p1_mcp{idx}_shapes_captured", sum(1 for n in names if n in SHAPES))
        emit(f"p1_mcp{idx}_values_outside_a", total(r, "x_out"))
        emit(f"p1_mcp{idx}_backend_calls", backend_calls[0])
        emit(f"p1_mcp{idx}_session_timed_out", r.timed_out)
    mcp_shapes = {n: SHAPES[n] for _s, _c, names, _st in mcp_cases for n in names if n in SHAPES}
    (worktree / ".m9e" / "p1_mcp_shapes.json").write_text(
        json.dumps(mcp_shapes, indent=2, sort_keys=True), encoding="utf-8", newline="\n"
    )

    # P5 (msg-11907 §2, msg-11909 §2): cancel the session task while the shim's child runs.
    p5_dir = worktree / ".m9e" / "p5"
    p5_dir.mkdir(exist_ok=True)
    started = p5_dir / "started.pid"
    with contextlib.suppress(FileNotFoundError):
        started.unlink()
    p5_body = fault_script(
        p5_dir,
        "p5",
        p5_child_source(started),
    )
    emit("p5_bound_s", int(P5_BOUND_S))
    sup = P5Supervisor()
    p5_ledger = Ledger()
    p5_st = StubState(
        ledger=p5_ledger, marker=marker, script=[p1_steps["read"], end], needles=needles
    )
    p5_srv = make_stub(p5_st)
    threading.Thread(target=p5_srv.serve_forever, daemon=True).start()
    p5_out: dict[str, float] = {}

    async def p5() -> None:
        env_port = p5_srv.server_address[1]
        with tempfile.TemporaryDirectory(dir=worktree / ".m9e") as cfg_dir:
            opts = ClaudeAgentOptions(
                model=MAIN_MODEL,
                cwd=str(worktree),
                env={
                    "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{env_port}",
                    "ANTHROPIC_API_KEY": "sk-ant-synthetic-m9e-" + "0" * 16,
                    "ANTHROPIC_AUTH_TOKEN": "",
                    "CLAUDE_CODE_OAUTH_TOKEN": "",
                    "CLAUDE_CONFIG_DIR": cfg_dir,
                    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
                    "DISABLE_AUTOUPDATER": "1",
                    "ANTHROPIC_SMALL_FAST_MODEL": SMALL_MODEL,
                    "ANTHROPIC_DEFAULT_HAIKU_MODEL": SMALL_MODEL,
                },
                hooks=hooks_with(p5_ledger, marker, body_argv=p5_body),  # type: ignore[arg-type]
                permission_mode="bypassPermissions",
                setting_sources=[],
                max_turns=8,
            )
            transport = RecordingTransport(prompt="go", options=opts)

            async def drive() -> None:
                async for _m in query(prompt="go", options=opts, transport=transport):
                    pass

            task = asyncio.create_task(drive())
            t0 = time.perf_counter()
            while not started.exists() and time.perf_counter() - t0 < 90 and not task.done():
                sup.own(transport.cli_pid)  # the CLI is owned as soon as it is known
                await asyncio.sleep(0.2)
            sup.own(transport.cli_pid)
            if not started.exists():
                p5_out["started"] = 0
                task.cancel()
                done, _pending = await asyncio.wait({task}, timeout=P5_BOUND_S)
                if not done:
                    p5_out["driver_stuck"] = 1
                return
            p5_out["started"] = 1
            child_pid = int(started.read_text() or "0")
            sup.own(child_pid)
            if child_pid <= 0:  # #688 gate Obj-1-3: never measure PID 0
                p5_out["started"] = 0
                return
            cancel_seq = p5_ledger.add("cancel_start")
            tc = time.perf_counter()
            task.cancel()
            reraised = 0
            # #688 gate Obj-1-2: the P5_BOUND_S bound is enforced here; a driver still stuck at the
            # deadline is a failing result, and P5Supervisor ends the process.
            done, _pending = await asyncio.wait({task}, timeout=P5_BOUND_S)
            if not done:
                p5_out["driver_stuck"] = 1
            else:
                try:
                    task.result()
                except asyncio.CancelledError:
                    reraised = 1
                except BaseException:
                    reraised = 0
            p5_out["reraised"] = reraised
            cli_pid = transport.cli_pid
            # observe until both processes are gone, bounded at P5_BOUND_S
            while time.perf_counter() - tc < P5_BOUND_S:
                child_gone = not psutil.pid_exists(child_pid)
                cli_gone = cli_pid is None or not psutil.pid_exists(cli_pid)
                if child_gone and cli_gone:
                    break
                await asyncio.sleep(0.2)
            p5_out["end_ms"] = round((time.perf_counter() - tc) * 1000)
            p5_out["child_gone"] = int(not psutil.pid_exists(child_pid))
            p5_out["cli_gone"] = int(cli_pid is not None and not psutil.pid_exists(cli_pid))
            p5_out["cli_pid_known"] = int(cli_pid is not None)
            after = [n for sq, n in p5_ledger.of("req") if sq > cancel_seq]
            p5_out["reqs_after_cancel"] = len(after)
            p5_out["values_after_cancel"] = sum(n.get("x_out", 0) for n in after)
            with contextlib.suppress(Exception):
                await transport.close()

    # #688 gate Obj-1-2 / Obj-2-1: the deadline is owned outside the loop (P5Supervisor).
    sup.arm(P5_SUPERVISOR_S)
    try:
        asyncio.run(p5())
    finally:
        sup.cancel()
        p5_srv.shutdown()
        p5_srv.server_close()
    for k in (
        "started",
        "driver_stuck",
        "reraised",
        "child_gone",
        "cli_pid_known",
        "cli_gone",
        "end_ms",
        "reqs_after_cancel",
        "values_after_cancel",
    ):
        emit(f"p5_{k}", int(p5_out.get(k, 0)))
    p5_pass = (
        p5_out.get("started") == 1
        and p5_out.get("driver_stuck", 0) == 0
        and p5_out.get("reraised") == 1
        and p5_out.get("child_gone") == 1
        and p5_out.get("cli_gone") == 1
        and p5_out.get("end_ms", 1e9) <= P5_BOUND_S * 1000
        and p5_out.get("values_after_cancel", 1) == 0
    )
    emit("p5_verdict", 1 if p5_pass else (2 if p5_out.get("started") != 1 else 0))

    # S1 and S3a-S3d: fault bodies through the production shim.
    faults_dir = worktree / ".m9e" / "faults"
    faults_dir.mkdir(exist_ok=True)
    port_ref = [0]
    fb = fault_bodies(faults_dir, port_ref, marker)

    def fault_case(prefix: str, key: str, want: int) -> Run:
        def hooks_fn(lg: Ledger) -> dict[Any, list[HookMatcher]]:
            return hooks_with(lg, marker, body_argv=fb[key]())

        # the stub port is known only once the stub is up; build hooks lazily inside run_case
        ledger = Ledger()
        st = StubState(ledger=ledger, marker=marker, script=[bash, end])
        srv = make_stub(st)
        port_ref[0] = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        sc = [0]
        with tempfile.TemporaryDirectory(dir=worktree / ".m9e") as cfg:
            try:
                ec, to, res, err = asyncio.run(
                    _session(worktree, Path(cfg), st, port_ref[0], hooks_fn(ledger), {}, sc)
                )
            finally:
                ledger.add("cli_exit_collected")
                srv.shutdown()
                srv.server_close()
                ledger.add("stub_closed")
        run = Run(ledger, st, ec, to, res, err, sc[0])
        h_judgement(prefix, run, want, fault=(key != "s1"))
        return run

    fault_case("s1", "s1", 1)
    fault_case("s3a", "s3a", 2)
    for i in range(4):
        fault_case(f"s3b{i}", f"s3b{i}", 2)
    # S3c: also count the marker on this process's fd 2 and on the CLI's stderr.
    rfd, wfd = os.pipe()
    saved = os.dup(2)
    os.dup2(wfd, 2)
    os.close(wfd)
    buf = io.BytesIO()
    reader = threading.Thread(
        target=lambda: buf.write(b"".join(iter(lambda: os.read(rfd, 65536), b""))), daemon=True
    )
    reader.start()
    try:
        run = fault_case("s3c", "s3c", 2)
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        reader.join(timeout=5)
        os.close(rfd)
    emit("s3c_harness_stderr_markers", buf.getvalue().decode("utf-8", "replace").count(marker))
    emit("s3c_cli_stderr_markers", run.stderr_markers)
    t0 = time.perf_counter()
    s3d_from = len(CHILD_MS)  # only timings S3d itself contributed count as S3d's
    run = fault_case("s3d", "s3d", 2)
    s3d_ms = CHILD_MS[s3d_from:]
    emit("s3d_hook_timed", len(s3d_ms) > 0)
    emit("s3d_hook_ms", round(s3d_ms[-1]) if s3d_ms else 0)
    emit("s3d_hook_within_matcher_timeout", bool(s3d_ms) and s3d_ms[-1] < 30000)
    emit("s3d_case_ms", round((time.perf_counter() - t0) * 1000))

    # S3e: shim import failure fails the builder before any session (no stub request possible).
    code = (
        "import sys\nsys.modules['spirrow_mindwire.redaction.shim'] = None\n"
        "try:\n    import spirrow_mindwire.redaction.hooks\nexcept ImportError:\n    sys.exit(3)\n"
        "sys.exit(0)\n"
    )
    rc = subprocess.run(
        [sys.executable, "-I", "-c", code],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=60,
        check=False,
    ).returncode
    emit("s3e_builder_failed", rc == 3)

    # L: launcher path needs a [turn.isolation] OS user; not available in this sandbox.
    emit("l_measured", 0)

    ms = sorted(CHILD_MS)
    if ms:
        emit("shim_child_ms_p50", round(statistics.median(ms), 1))
        emit("shim_child_ms_max", round(ms[-1], 1))
    emit("status_ok", 1)


if __name__ == "__main__":
    try:
        main(Path(sys.argv[1]).resolve())
    finally:
        sys.stdout.write("".join(line + "\n" for line in OUT))
        sys.stdout.flush()
