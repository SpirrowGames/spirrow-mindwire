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

import anyio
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

sys.path.insert(0, str(Path(__file__).resolve().parent))
from m9g_cli_killer import CliKiller, evaluate

MAIN_MODEL = "claude-sonnet-4-5"
SMALL_MODEL = "stub-small-model"
SESSION_TIMEOUT_S = 150.0
OUT: list[str] = []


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
    #: M-9g stage 1 (msg-12119 / msg-12121): keep a per-request sequence record. Allowed items
    #: only: times on the shared clock, the main flag, tool_result ids, and per value-id /
    #: location occurrence counts. Never a body, a header or a value (C-42).
    diag: bool = False
    reqs: list[dict[str, Any]] = field(default_factory=list)
    #: when the stub finished sending each tool_use response, by tool_use_id
    tool_use_sent_ns: list[tuple[str, int]] = field(default_factory=list)


_ROLE = {"system": 0, "user": 1, "assistant": 2}
_BTYPE = {"text": 1, "tool_result": 2}


def occurrences(
    req: dict[str, Any], needles: tuple[str, ...]
) -> dict[tuple[int, int, int, str], int]:
    """Per (value id, role, block type, tool_use_id) occurrence counts; values are not kept."""
    out: dict[tuple[int, int, int, str], int] = {}

    def add(role: int, btype: int, tid: str, obj: Any) -> None:
        for vi, v in enumerate(needles, start=1):
            n = _count(obj, v)
            if n:
                key = (vi, role, btype, tid)
                out[key] = out.get(key, 0) + n

    add(0, 1, "", req.get("system", ""))
    for msg in req.get("messages", []):
        content = msg.get("content")
        blocks = [{"type": "text", "text": content}] if isinstance(content, str) else content or []
        role = _ROLE.get(str(msg.get("role")), 3)
        for b in blocks:
            if not isinstance(b, dict):
                add(role, 3, "", b)
                continue
            tid = str(b.get("tool_use_id") or "")
            add(role, _BTYPE.get(str(b.get("type")), 3), tid, b)
    return out


def _count(obj: Any, needle: str) -> int:
    return json.dumps(obj, ensure_ascii=False).count(needle)


def _partition(req: dict[str, Any], st: StubState) -> dict[str, int]:
    """Per-request counts by block class (msg-10317 §1 / msg-10319 §1); body is not kept."""
    m = st.marker
    c = {"m_a": 0, "m_tbg": 0, "m_t": 0, "m_n": 0, "repl": 0, "unclassified": 0}
    c.update({"x_out": 0, "keep": 0})
    c["m_n"] += _count(req.get("system", ""), m)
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
                    c["keep"] += sum(1 for k in st.keeps if _count(b, k))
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

        def handle_one_request(self) -> None:
            # M-9g: the first byte of the next request, stamped when it is readable. A byte
            # already buffered is stamped late, never early.
            self._first_ns = 0
            if st.diag:
                with contextlib.suppress(Exception):
                    if not self.rfile.peek(1):
                        self.close_connection = True
                        return
                self._first_ns = time.perf_counter_ns()
            super().handle_one_request()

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
                done_ns = time.perf_counter_ns()  # body fully received: real time <= this
                if "count_tokens" in self.path:
                    self._send(200, "application/json", b'{"input_tokens": 1}')
                    return
                req = json.loads(raw)
                del raw
                main = req.get("model") == MAIN_MODEL and bool(req.get("tools"))
                with st.lock:
                    counts = _partition(req, st)
                    st.ledger.add("req", main=int(main), **counts)
                    if st.diag:
                        tids = sorted(
                            {
                                str(b.get("tool_use_id"))
                                for m in req.get("messages", [])
                                if isinstance(m.get("content"), list)
                                for b in m["content"]
                                if isinstance(b, dict) and b.get("type") == "tool_result"
                            }
                        )
                        st.reqs.append(
                            {
                                "first_ns": self._first_ns,
                                "done_ns": done_ns,
                                "main": int(main),
                                "tool_results": tids,
                                "occ": occurrences(req, st.needles),
                            }
                        )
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
                if st.diag and stop == "tool_use":
                    with st.lock:
                        st.tool_use_sent_ns.append((tid, time.perf_counter_ns()))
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
#: M-9g: (kind, tool_use_id, perf_counter_ns) for each shim callback start / return / raise.
HOOK_EVENTS: list[tuple[str, str, int]] = []
#: M-9f P1: per tool name, the JSON skeleton (keys and leaf types, never values) of tool_response.
SHAPES: dict[str, Any] = {}


def skeleton(value: Any) -> Any:
    """Keys and leaf type names only, so a captured shape carries no value (C-42)."""
    if isinstance(value, dict):
        return {k: skeleton(v) for k, v in value.items()}
    if isinstance(value, list):
        return [skeleton(v) for v in value[:1]]
    return type(value).__name__


def wrap(cb: Any, ledger: Ledger, marker: str, killer: CliKiller | None = None) -> Any:
    """Sandbox wrapper around the production shim callback (msg-11017 §3, msg-10429 §2).

    With ``killer`` (M-9g stage 2, P5 harness only): on a cancellation, the CLI is terminated
    through the harness-owned handle and the exit waited for (shielded, at most 5 s) before the
    cancellation is re-raised; it is re-raised whatever the outcome (P5 condition 3).
    """

    async def wrapper(data: Any, tid: str | None, ctx: Any) -> dict[str, Any]:
        ledger.add("hook_start", m_in=_count(data, marker))
        HOOK_EVENTS.append(("start", str(tid), time.perf_counter_ns()))
        if isinstance(data, dict) and isinstance(data.get("tool_name"), str):
            SHAPES.setdefault(data["tool_name"], skeleton(data.get("tool_response")))
        t0 = time.perf_counter()
        raised = 0
        out: dict[str, Any] = {}
        try:
            out = await cb(data, tid, ctx)
            return out
        except BaseException as exc:
            raised = 1
            if killer is not None and isinstance(exc, asyncio.CancelledError):
                with anyio.CancelScope(shield=True):
                    await killer.intervene()
            raise
        finally:
            CHILD_MS.append((time.perf_counter() - t0) * 1000.0)
            HOOK_EVENTS.append(("raise" if raised else "return", str(tid), time.perf_counter_ns()))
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
    killer: CliKiller | None = None,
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
                hooks=[wrap(inner, ledger, marker, killer)],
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
    killer: CliKiller | None = None

    async def connect(self) -> None:
        await super().connect()
        if self._process is not None:
            if self.killer is not None:  # synchronous, right after spawn (m9g_cli_killer)
                self.killer.capture(self._process)
            # M-9h: the launcher is the SDK's process; the CLI is the one the killer verified
            self.cli_pid = getattr(self.killer, "cli_pid", 0) or self._process.pid

    async def close(self) -> None:
        proc = self._process
        await super().close()
        if proc is not None:
            self.exit_code = proc.returncode


# The fixed hook-callback text the CLI writes to its stderr at teardown when it stops background
# tasks (seen in the E4 runs of msg-12403). msg-12404 / msg-12406: record per case only whether it
# appeared, as a count of this fixed text; never any other stderr content (C-42).
BG_STOPPED_TEXT = "background tasks were running and are now stopped"


@dataclass
class Run:
    ledger: Ledger
    st: StubState
    exit_code: int | None
    timed_out: bool
    results: int
    result_error: int
    stderr_markers: int
    stderr_bg_stopped: int = 0  # count of BG_STOPPED_TEXT on the CLI's stderr callback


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
        if len(stderr_count) > 1:
            stderr_count[1] += line.count(BG_STOPPED_TEXT)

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
    stderr_count = [0, 0]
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
    return Run(ledger, st, ec, to, res, err, stderr_count[0], stderr_count[1])


# --------------------------------------------------------------------------- judgements


def reqs_after(run: Run, seq: int) -> int:
    return sum(1 for s, n in run.ledger.of("req") if s > seq and n.get("main"))


def total(run: Run, key: str) -> int:
    return sum(n.get(key, 0) for _s, n in run.ledger.of("req"))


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


def p1_setup(worktree: Path) -> tuple[tuple[str, ...], tuple[str, ...], dict[str, Step]]:
    """P1 data (msg-11909 §1): synthetic values in one file; returns needles, keeps, steps."""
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
    return needles, keeps, p1_steps


def p1_cases(
    worktree: Path,
    marker: str,
    needles: tuple[str, ...],
    keeps: tuple[str, ...],
    p1_steps: dict[str, Step],
    end: Step,
    prefix: str = "p1",
) -> None:
    """P1 Read / Grep / Glob, one session each, production body (msg-11909 §1)."""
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
        emit(f"{prefix}_{name}_hook_verdict", he[1]["verdict"] if he else 0)
        emit(f"{prefix}_{name}_values_outside_a", total(r, "x_out"))
        emit(f"{prefix}_{name}_kept_values", total(r, "keep"))
        emit(f"{prefix}_{name}_main_requests", r.st.main_requests)
        emit(f"{prefix}_{name}_session_timed_out", r.timed_out)


_BG_CHILD = (
    "import os, sys, time\n"
    "p = sys.argv[1]\n"
    "open(p + '.tmp', 'w').write(f'{os.getpid()} {time.perf_counter_ns()}')\n"
    "os.replace(p + '.tmp', p)\n"
    "if sys.argv[2] == 'sleep':\n    time.sleep(120)\n"
)


def bg_child_argv(pidfile: Path, mode: str) -> list[str]:
    """The exact argv ``bg_child_step`` gives the background child; E6 validates against it."""
    py = Path(str(getattr(sys, "_base_executable", sys.executable))).as_posix()
    script = (pidfile.parent / "bgchild.py").as_posix()
    return [py, "-I", script, pidfile.as_posix(), mode]


def _same_argv(got: list[str], want: list[str]) -> bool:
    """Element-wise argv equality; the three path elements compare by normalised path."""
    if len(got) != len(want):
        return False
    norm = lambda a: os.path.normcase(os.path.normpath(a))  # noqa: E731
    return all(
        (norm(g) == norm(w)) if k in (0, 2, 3) else (g == w)
        for k, (g, w) in enumerate(zip(got, want, strict=True))
    )


def bg_child_step(pidfile: Path, mode: str) -> Step:
    """M-9h P5-child (msg-12281 Obj-29-7): a Bash step that starts one known background child.

    The child writes its pid and the ready time (the ready mark) by rename, then sleeps ("sleep")
    or exits at once ("exit": the control case of msg-12283 Obj-30-5). Pids and times only.
    """
    script = pidfile.parent / "bgchild.py"
    script.write_text(_BG_CHILD, encoding="utf-8", newline="\n")
    py, _, sp, pf, md = bg_child_argv(pidfile, mode)
    cmd = f'"{py}" -I "{sp}" "{pf}" {md} </dev/null >/dev/null 2>&1 &'
    return Step("tool", "Bash", {"command": cmd, "description": "start a background child"})


def control_established(o: dict[str, Any]) -> bool:
    """E4's negative control counts only when its own exit before the cancel was established on
    a retained handle (tests/test_m9h_harness_classify.py::test_control_established)."""
    return o.get("ready") == 1 and o.get("handle_opened") == 1 and o.get("self_exit") == 1


def child_pass(est: bool, v: int, o: dict[str, Any]) -> bool:
    """E4 pass: every observation established; an unavailable (-1) one never satisfies it
    (tests/test_m9h_harness_classify.py::test_failed_liveness_wait_is_unavailable_and_never_a_pass)."""
    return bool(
        est
        and v == 1
        and o.get("ready") == 1
        and o.get("handle_opened") == 1
        and o.get("alive_before_cancel") == 1
        and o.get("in_job") == 1
        and o.get("child_ended") == 1
        and o.get("job_active") == 0
    )


def session_normal_end(r: Any) -> bool:
    """E6: exit 0, no timeout, a result and no error result
    (tests/test_m9h_harness_classify.py::test_session_normal_end)."""
    return bool(r.exit_code == 0 and not r.timed_out and r.results >= 1 and r.result_error == 0)


class ChildWatch:
    """E6 (PR-gate #708 round 2 obj 3): retain the background child's identity during the session.

    A thread waits for the pid file and, while the session is still running, takes a
    :class:`psutil.Process` for the pid and keeps it only when that process's whole argv equals
    :func:`bg_child_argv` (executable, ``-I``, script, this pid file, mode) — merely naming the
    pid file is not enough (round 3 obj 1;
    tests/test_m9h_harness_classify.py::test_child_watch_unrelated_process_naming_the_pidfile_is_rejected).
    ``psutil.Process.is_running`` compares the creation time, so a PID reused after validation
    is not read as the child. ``survives()`` is
    1 / 0 for a validated child and -1 when identity was not established
    (tests/test_m9h_harness_classify.py::test_child_watch_*).
    """

    def __init__(self, pidfile: Path, timeout_s: float = 60.0, mode: str = "sleep") -> None:
        self.pidfile, self.timeout_s, self.mode = pidfile, timeout_s, mode
        self.proc: Any = None
        self._stop = threading.Event()
        self._t = threading.Thread(target=self._run, daemon=True)

    def start(self) -> ChildWatch:
        self._t.start()
        return self

    def _run(self) -> None:
        end = time.monotonic() + self.timeout_s
        while not self._stop.is_set() and time.monotonic() < end:
            if self.pidfile.exists():
                self.proc = self.validate(self.pidfile, self.mode)
                return
            time.sleep(0.01)

    @staticmethod
    def validate(pidfile: Path, mode: str = "sleep") -> Any:
        try:
            proc = psutil.Process(int(pidfile.read_text().split()[0]))
            argv = list(proc.cmdline())
        except Exception:
            return None
        return proc if _same_argv(argv, bg_child_argv(pidfile, mode)) else None

    def stop(self) -> None:
        self._stop.set()
        self._t.join(timeout=5)

    def survives(self) -> int:
        if self.proc is None:
            return -1
        try:
            return int(self.proc.is_running())
        except Exception:
            return -1


def e6_survival(normal_end: bool, watch: ChildWatch) -> int:
    """-1 unless the session ended normally AND the child's identity was retained."""
    return watch.survives() if normal_end else -1


def child_before_cancel(
    pidfile: Path, killer: Any, obs: dict[str, Any], expect_exit: bool = False
) -> None:
    """Before the cancel: ready mark seen, handle opened, alive (WAIT_TIMEOUT) and in the job."""
    end = time.monotonic() + 10
    while not pidfile.exists() and time.monotonic() < end:
        time.sleep(0.01)
    obs["ready"] = int(pidfile.exists())
    ops = getattr(killer, "ops", None)
    if not obs["ready"] or ops is None:
        return
    try:
        h = ops.open_process(int(pidfile.read_text().split()[0]))
    except Exception:
        obs["handle_opened"] = 0
        return
    obs["handle_opened"], obs["_h"] = 1, h
    if expect_exit:
        # The control (PR-gate #708 obj 5): its own exit is established BEFORE the cancel on the
        # retained handle; 1 = exited by itself, 0 = still alive after 10 s, -1 = wait failed.
        try:
            obs["self_exit"] = int(ops.wait(h, 10.0))
        except Exception:
            obs["self_exit"] = -1
    obs["alive_check_ns"] = time.perf_counter_ns()
    try:  # signaled() raises on WAIT_FAILED: a failed wait is unavailable (-1), never "alive"
        obs["alive_before_cancel"] = int(not ops.signaled(h))
    except Exception:
        obs["alive_before_cancel"] = -1
    try:
        obs["in_job"] = int(killer.job is not None and ops.in_job(h, killer.job))
    except Exception:
        obs["in_job"] = 0


def child_after_cancel(killer: Any, obs: dict[str, Any], budget_s: float) -> None:
    """After the cancel: the opened handle's wait AND the job's ActiveProcesses == 0."""
    h = obs.pop("_h", None)
    if h is None:
        return
    ops = killer.ops
    try:
        obs["child_ended"] = int(ops.wait(h, min(budget_s, 10.0)))
        obs["end_check_ns"] = time.perf_counter_ns()
        obs["job_active"] = ops.job_active(killer.job) if killer.job is not None else -1
    except Exception:
        obs["job_active"] = -1
    finally:
        ops.close(h)


def p5_case(
    worktree: Path,
    marker: str,
    needles: tuple[str, ...],
    read: Step,
    end: Step,
    diag: dict[str, Any] | None = None,
    killer: Any = None,
    cli_path: str | None = None,
    extra_env: dict[str, str] | None = None,
    child: str = "",
    child_obs: dict[str, Any] | None = None,
) -> dict[str, float]:
    """P5 (msg-11907 §2, msg-11909 §2): cancel the session task while the shim's child runs.

    M-9h (msg-12281 E3/E4): ``cli_path`` / ``extra_env`` start the session through the job
    launcher with :class:`m9h_job_session.JobKiller` as ``killer``. ``child`` ("sleep" or the
    control "exit", msg-12283 Obj-30-5) adds a Bash step that starts one known background child
    before the Read; ``child_obs`` then receives its observations (see :func:`m9h.p5_child`).

    Returns the P5 measurements; :func:`p5_verdict` judges them unchanged. With ``diag`` (M-9g
    stage 1, msg-12119 / msg-12121) the same run also fills an allowed-items-only sequence
    record (times, kinds, ids, counts; never a value, C-42). The P5 case itself is unchanged.
    """
    p5_dir = worktree / ".m9e" / "p5"
    p5_dir.mkdir(exist_ok=True)
    started = p5_dir / "started.pid"
    with contextlib.suppress(FileNotFoundError):
        started.unlink()
    p5_body = fault_script(
        p5_dir,
        "p5",
        "import os, time\n"
        # pid, then the child's start on the shared clock (M-9g record item 2); this child
        # never writes to stdout, so it has no pre-write / post-write time by construction
        f"open({str(started)!r}, 'w').write(f'{{os.getpid()}} {{time.perf_counter_ns()}}')\n"
        "while True:\n    time.sleep(1)\n",
    )
    p5_ledger = Ledger()
    script = [read, end]
    child_pidfile = p5_dir / "child.pid"
    with contextlib.suppress(FileNotFoundError):
        child_pidfile.unlink()
    if child:
        script = [bg_child_step(child_pidfile, child), read, end]
    p5_st = StubState(
        ledger=p5_ledger, marker=marker, script=script, needles=needles, diag=diag is not None
    )
    HOOK_EVENTS.clear()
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
                    **(extra_env or {}),
                },
                hooks=hooks_with(  # type: ignore[arg-type]
                    p5_ledger, marker, body_argv=p5_body, killer=killer
                ),
                permission_mode="bypassPermissions",
                setting_sources=[],
                max_turns=8,
                cli_path=cli_path,
            )
            transport = RecordingTransport(prompt="go", options=opts)
            transport.killer = killer

            async def drive() -> None:
                async for _m in query(prompt="go", options=opts, transport=transport):
                    pass

            task = asyncio.create_task(drive())
            if diag is not None:
                diag["t0_ns"] = time.perf_counter_ns()
            t0 = time.perf_counter()
            while not started.exists() and time.perf_counter() - t0 < 90 and not task.done():
                await asyncio.sleep(0.2)
            if not started.exists():
                p5_out["started"] = 0
                task.cancel()
                with contextlib.suppress(BaseException):
                    await task
                return
            p5_out["started"] = 1
            pid_ns = (started.read_text() or "0").split()
            child_pid = int(pid_ns[0])
            if diag is not None and len(pid_ns) > 1:
                diag["child_start_ns"] = int(pid_ns[1])
            if child and child_obs is not None:
                child_before_cancel(child_pidfile, killer, child_obs, child == "exit")
            cancel_seq = p5_ledger.add("cancel_start")
            if diag is not None:
                diag["cancel_start_ns"] = time.perf_counter_ns()
            tc = time.perf_counter()
            task.cancel()
            reraised = 0
            try:
                await task
            except asyncio.CancelledError:
                reraised = 1
            except BaseException:
                reraised = 0
            p5_out["reraised"] = reraised
            if diag is not None:
                diag["cancel_return_ns"] = time.perf_counter_ns()
            cli_pid = transport.cli_pid
            # observe until both processes are gone, bounded at 40 s
            while time.perf_counter() - tc < 40:
                child_gone = not psutil.pid_exists(child_pid)
                cli_gone = cli_pid is None or not psutil.pid_exists(cli_pid)
                if diag is not None:  # first poll that saw each gone (0.2 s polling)
                    now = time.perf_counter_ns()
                    if child_gone:
                        diag.setdefault("child_gone_ns", now)
                    if cli_gone and cli_pid is not None:
                        diag.setdefault("cli_gone_ns", now)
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
            if child and child_obs is not None:
                child_after_cancel(killer, child_obs, max(0.0, 40 - (time.perf_counter() - tc)))
            with contextlib.suppress(Exception):
                await transport.close()

    try:
        asyncio.run(p5())
    finally:
        if killer is not None:
            killer.release()
        p5_srv.shutdown()
        p5_srv.server_close()
    if diag is not None:
        diag["reqs"] = list(p5_st.reqs)
        diag["tool_use_sent_ns"] = list(p5_st.tool_use_sent_ns)
        diag["hooks"] = list(HOOK_EVENTS)
        diag["hook_end"] = [n for _s, n in p5_ledger.of("hook_end")]
    return p5_out


def p5_verdict(p5_out: dict[str, float]) -> int:
    """The P5 pass rule of msg-11907 §2 / msg-11909 §2, unchanged: 1 pass, 0 fail, 2 undecided."""
    p5_pass = (
        p5_out.get("started") == 1
        and p5_out.get("reraised") == 1
        and p5_out.get("child_gone") == 1
        and p5_out.get("cli_gone") == 1
        and p5_out.get("end_ms", 1e9) <= 40000
        and p5_out.get("values_after_cancel", 1) == 0
    )
    return 1 if p5_pass else (2 if p5_out.get("started") != 1 else 0)


def emit_p5(prefix: str, p5_out: dict[str, float]) -> None:
    emit(f"{prefix}_bound_s", 40)
    for k in (
        "started",
        "reraised",
        "child_gone",
        "cli_pid_known",
        "cli_gone",
        "end_ms",
        "reqs_after_cancel",
        "values_after_cancel",
    ):
        emit(f"{prefix}_{k}", int(p5_out.get(k, 0)))
    emit(f"{prefix}_verdict", p5_verdict(p5_out))


# --------------------------------------------------------------------------- M-9g stage 1

#: representative-category codes, in the priority order of msg-12121 (Obj-24-2):
#: G1-confirmed > G1 > G2 > H4 > undecidable > G3
M9G_REP = {"g1c": 1, "g1": 2, "g2": 3, "h4": 4, "u": 5, "g3": 6}
#: child result kinds (msg-12119 record item 2)
_KIND = {3: 1, 1: 2, 2: 3}  # wrapper verdict -> 1 replacement, 2 shape_mismatch, 3 internal_error


def m9g_judge(prefix: str, diag: dict[str, Any]) -> int:
    """Sequence table and categories for one P5 run (msg-12119 as amended by msg-12121).

    Observations only; no cause is asserted (msg-12119 Obj-23-1). X is the tool_use the stub
    issued. The P5 child never writes to stdout, so it has no pre-write / post-write time; a
    child that wrote would need both, and a pre-write without a post-write is undecidable.
    "Increased" occurrences compare each later request with the last request fully received
    before X's tool_use was sent, per value id and location, non-assistant blocks only
    (assistant blocks are the stub's own output). H4 needs a direct observation of another
    route, which this harness has no instrument for, so it is never set here.
    """
    missing: list[str] = []
    sent = diag.get("tool_use_sent_ns") or []
    x_tid, x_sent = sent[0] if sent else ("", 0)
    reqs: list[dict[str, Any]] = diag.get("reqs") or []
    hooks = [(k, t, ns) for k, t, ns in diag.get("hooks") or [] if t == x_tid]
    h_start = next((ns for k, _t, ns in hooks if k == "start"), 0)
    h_end = next(((k, ns) for k, _t, ns in hooks if k in ("return", "raise")), ("", 0))
    ends = diag.get("hook_end") or []
    if h_end[0] == "raise":
        kind = 4  # ended before writing
    elif ends:
        kind = _KIND.get(int(ends[0].get("verdict", 0)), 0)
    else:
        kind = 0
    pre_ns = int(diag.get("pre_write_ns", 0))
    post_ns = int(diag.get("post_write_ns", 0))
    not_written = kind == 4 and not pre_ns and not post_ns
    for name, present in (
        ("t0", "t0_ns" in diag),
        ("child_start", "child_start_ns" in diag),
        ("cancel_start", "cancel_start_ns" in diag),
        ("cancel_return", "cancel_return_ns" in diag),
        ("child_gone", "child_gone_ns" in diag),
        ("cli_gone", "cli_gone_ns" in diag),
        ("x_sent", bool(x_sent)),
        ("hook_start", bool(h_start)),
        ("hook_end", bool(h_end[1])),
        ("hook_kind", kind != 0),
        ("write_times", not_written or bool(pre_ns and post_ns)),
    ):
        if not present:
            missing.append(name)
    base_i = max((i for i, r in enumerate(reqs) if x_sent and r["done_ns"] < x_sent), default=-1)
    if base_i < 0:
        missing.append("baseline_request")
    base = reqs[base_i]["occ"] if base_i >= 0 else {}
    times = [
        int(diag[k])
        for k in ("t0_ns", "child_start_ns", "cancel_start_ns", "cancel_return_ns")
        if k in diag
    ]
    times += [r["first_ns"] for r in reqs if r["first_ns"]] + [r["done_ns"] for r in reqs]
    origin = min(times) if times else 0

    def us(ns: int) -> int:
        return max(0, (ns - origin) // 1000)

    for k in ("t0", "child_start", "cancel_start", "cancel_return", "child_gone", "cli_gone"):
        if f"{k}_ns" in diag:
            emit(f"{prefix}_{k}_us", us(int(diag[f"{k}_ns"])))
    if x_sent:
        emit(f"{prefix}_x_sent_us", us(x_sent))
    if h_start:
        emit(f"{prefix}_hook_start_us", us(h_start))
    if h_end[1]:
        emit(f"{prefix}_hook_end_us", us(h_end[1]))
    emit(f"{prefix}_hook_kind", kind)
    emit(f"{prefix}_child_wrote", int(bool(pre_ns)))
    if pre_ns:
        emit(f"{prefix}_pre_write_us", us(pre_ns))
    if post_ns:
        emit(f"{prefix}_post_write_us", us(post_ns))
    emit(f"{prefix}_requests", len(reqs))
    emit(f"{prefix}_baseline_request", base_i + 1)
    obs = dict.fromkeys(M9G_REP, 0)
    any_inc = False
    for j, r in enumerate(reqs, start=1):
        q = f"{prefix}_q{j}"
        emit(f"{q}_first_us", us(r["first_ns"]) if r["first_ns"] else 0)
        emit(f"{q}_first_known", int(bool(r["first_ns"])))
        emit(f"{q}_done_us", us(r["done_ns"]))
        emit(f"{q}_main", r["main"])
        emit(f"{q}_has_x_result", int(x_tid in r["tool_results"]))
        emit(f"{q}_after_cancel", int(r["done_ns"] > int(diag.get("cancel_start_ns", 1 << 62))))
        inc_v: dict[int, int] = {}
        inc_x = inc_other = 0
        if j - 1 > base_i >= 0:
            for (vi, role, btype, tid), c in r["occ"].items():
                if role == _ROLE["assistant"]:
                    continue
                d = c - base.get((vi, role, btype, tid), 0)
                if d > 0:
                    inc_v[vi] = inc_v.get(vi, 0) + d
                    if btype == _BTYPE["tool_result"] and tid == x_tid:
                        inc_x += d
                    else:
                        inc_other += d
        for vi, d in sorted(inc_v.items()):
            emit(f"{q}_v{vi}_inc", d)
        inc = inc_x + inc_other
        emit(f"{q}_inc", inc)
        emit(f"{q}_inc_x_result", inc_x)
        emit(f"{q}_inc_other", inc_other)
        if not inc:
            continue
        any_inc = True
        first_known = bool(r["first_ns"])
        g1c = bool(pre_ns) and r["done_ns"] < pre_ns
        g1 = (first_known and bool(pre_ns) and r["first_ns"] < pre_ns) or not_written
        g2 = first_known and bool(post_ns) and r["first_ns"] > post_ns
        between = not (g1c or g1 or g2)
        emit(f"{q}_g1c", g1c)
        emit(f"{q}_g1", g1)
        emit(f"{q}_g2", g2)
        emit(f"{q}_between", between)
        obs["g1c"] |= int(g1c)
        obs["g1"] |= int(g1 or g1c)
        obs["g2"] |= int(g2)
        obs["u"] |= int(between or not first_known)
    if missing:
        obs["u"] = 1
    if not any_inc:
        obs["g3"] = 1
    for name in missing:
        emit(f"{prefix}_missing_{name}", 1)
    emit(f"{prefix}_missing_count", len(missing))
    for k, v in obs.items():
        emit(f"{prefix}_obs_{k}", v)
    rep = next((code for k, code in M9G_REP.items() if obs[k]), M9G_REP["u"])
    if rep == M9G_REP["g3"] and missing:
        rep = M9G_REP["u"]
    emit(f"{prefix}_rep", rep)
    return len(missing)


def main_m9g(worktree: Path, runs: int = 5) -> None:
    """M-9g stage 1 (msg-12119 / msg-12121, go: Einstein after msg-12121): P1 re-measured once,
    then P5 ``runs`` times with the sequence record. P5's own rule is emitted per run unchanged
    (``m9g_r<i>_p5_*``); the diagnosis is a separate output (``m9g_r<i>_*``)."""
    (worktree / ".m9e").mkdir(exist_ok=True)
    marker = "ghp_" + secrets.token_hex(16)
    for n, v in zip(("major", "minor", "patch"), sdk_version.split(".")[:3], strict=True):
        emit(f"sdk_version_{n}", int(v))
    for n, v in zip(("major", "minor", "patch"), __cli_version__.split(".")[:3], strict=True):
        emit(f"cli_version_{n}", int(v))
    end = Step("text")
    needles, keeps, p1_steps = p1_setup(worktree)
    emit("m9g_values", len(needles))
    p1_cases(worktree, marker, needles, keeps, p1_steps, end, prefix="m9g_p1")
    emit("m9g_runs", runs)
    for i in range(1, runs + 1):
        diag: dict[str, Any] = {}
        out = p5_case(worktree, marker, needles, p1_steps["read"], end, diag=diag)
        emit_p5(f"m9g_r{i}_p5", out)
        m9g_judge(f"m9g_r{i}", diag)
    emit("status_ok", 1)


_REQ = {"not_run": 0, "ok": 1, "no_handle": 2, "already_exited": 3, "failed": 4}
_CONF = {"not_run": 0, "ok": 1, "timeout": 2, "interrupted": 3, "failed": 4}
_CAP = {
    "": 0,
    "not_attempted": 1,
    "not_windows": 2,
    "no_popen": 3,
    "source_closed": 4,
    "reaped": 5,
    "duplicate_failed": 6,
    "identity_mismatch": 7,
}
_EST = ("ok", "capture", "request", "confirm", "confirm_not_before_reraise", "records_missing")


def m9g2_run(
    prefix: str, out: dict[str, float], diag: dict[str, Any], k: CliKiller
) -> tuple[bool, int]:
    """One run of M-9g stage 2: P5 verdict (unchanged), intervention, diagnosis, kept apart
    (msg-12129 Obj-26-6). Returns (intervention established, P5 verdict)."""
    emit_p5(f"{prefix}_p5", out)
    missing = m9g_judge(prefix, diag)
    sent = diag.get("tool_use_sent_ns") or []
    x_tid = sent[0][0] if sent else ""
    reraise_ns = next(
        (ns for kind, t, ns in diag.get("hooks") or [] if t == x_tid and kind == "raise"), 0
    )
    ok, why = k.established(reraise_ns, records_complete=missing == 0)
    c0 = int(diag.get("cancel_start_ns", 0))

    def rel(ns: int) -> int:  # microseconds after cancel start; 0 if not recorded
        return (ns - c0) // 1000 if ns and c0 else 0

    emit(f"{prefix}_k_capture", _CAP.get(k.capture_fail, 99))
    emit(f"{prefix}_k_request", _REQ.get(k.request, 99))
    emit(f"{prefix}_k_confirm", _CONF.get(k.confirm, 99))
    emit(f"{prefix}_k_calls", k.calls)
    emit(f"{prefix}_k_request_after_cancel_us", rel(k.request_ns))
    emit(f"{prefix}_k_confirm_after_cancel_us", rel(k.confirm_ns))
    emit(f"{prefix}_k_reraise_after_cancel_us", rel(reraise_ns))
    emit(
        f"{prefix}_k_confirm_before_reraise", int(bool(k.confirm_ns and k.confirm_ns < reraise_ns))
    )
    emit(f"{prefix}_k_released", int(k.released))
    emit(f"{prefix}_k_established", int(ok))
    emit(f"{prefix}_k_reason", _EST.index(why.split(":")[0]))
    late = [r for r in diag.get("reqs") or [] if c0 and r["first_ns"] and r["first_ns"] > c0]
    emit(f"{prefix}_reqs_first_byte_after_cancel", len(late))
    emit(
        f"{prefix}_values_in_reqs_first_byte_after_cancel",
        sum(
            c
            for r in late
            for (_v, role, _b, _t), c in r["occ"].items()
            if role != _ROLE["assistant"]
        ),
    )
    return ok, p5_verdict(out)


def main_m9g2(worktree: Path, runs: int = 20) -> None:
    """M-9g stage 2 (msg-12129 / msg-12132, go: Einstein after msg-12132): P1 re-measured, then
    unchanged P5 ``runs`` times with the forced-termination experiment in the harness wrapper."""
    (worktree / ".m9e").mkdir(exist_ok=True)
    marker = "ghp_" + secrets.token_hex(16)
    for n, v in zip(("major", "minor", "patch"), sdk_version.split(".")[:3], strict=True):
        emit(f"sdk_version_{n}", int(v))
    for n, v in zip(("major", "minor", "patch"), __cli_version__.split(".")[:3], strict=True):
        emit(f"cli_version_{n}", int(v))
    end = Step("text")
    needles, keeps, p1_steps = p1_setup(worktree)
    emit("m9g2_values", len(needles))
    p1_cases(worktree, marker, needles, keeps, p1_steps, end, prefix="m9g2_p1")
    emit("m9g2_runs", runs)
    rows: list[tuple[bool, int]] = []
    for i in range(1, runs + 1):
        diag: dict[str, Any] = {}
        k = CliKiller()
        out = p5_case(worktree, marker, needles, p1_steps["read"], end, diag=diag, killer=k)
        rows.append(m9g2_run(f"m9g2_r{i}", out, diag, k))
    emit("m9g2_established_runs", sum(1 for est, _v in rows if est))
    emit("m9g2_p5_pass_runs", sum(1 for _e, v in rows if v == 1))
    emit("m9g2_eval", evaluate(rows, runs))
    emit("status_ok", 1)


class _StreamCount:
    """Streaming count of a fixed byte string (no whole-stream buffer, PR-gate #708 obj 12).

    Only a ``len(needle) - 1`` byte suffix is carried between chunks so a match split across
    two reads is still counted, and no match is counted twice.
    """

    def __init__(self, needle: bytes) -> None:
        # Nonempty only: an empty needle would never advance the scan (round 3 obj 2;
        # tests/test_m9h_stderr_count.py::test_empty_needle_is_rejected).
        if not needle:
            raise ValueError("_StreamCount needs a nonempty needle")
        self.needle, self.tail = needle, b""
        self.count = self.nbytes = 0
        self.eof = self.failed = False

    def feed(self, chunk: bytes) -> None:
        """Left-to-right non-overlapping matches, as ``bytes.count`` over the whole stream.

        Scanning resumes at the end of the last counted match or at the start of the last
        ``len(needle) - 1`` bytes, whichever is later: no position before that can start a
        match that is still incomplete, so the carried suffix is exactly what the next chunk
        may finish (tests/test_m9h_stderr_count.py::test_overlapping_needle_across_chunks).
        """
        self.nbytes += len(chunk)
        data = self.tail + chunk
        n = len(self.needle)
        pos = 0
        while True:
            i = data.find(self.needle, pos)
            if i < 0:
                break
            self.count += 1
            pos = i + n
        self.tail = data[max(pos, len(data) - (n - 1)) :] if n > 1 else b""


@contextlib.contextmanager
def fd2_text_count(text: str, out: dict[str, int]) -> Any:
    """Count ``text`` on this process's fd 2 while the block runs; ``out["count"]`` gets it.

    P5 sets no SDK stderr callback, so the SDK passes the CLI no stderr pipe of its own; the
    redirect is the one S3c uses and changes no session option. Only the count and the byte
    length are kept; the captured bytes are dropped when the block ends. ``out["captured"]`` is
    1 only when the reader finished, so an unfinished capture reads as unobserved (-1), not 0.
    """
    st = _StreamCount(text.encode("utf-8"))  # before fd 2 is redirected: may raise
    rfd, wfd = os.pipe()
    saved = os.dup(2)
    os.dup2(wfd, 2)
    os.close(wfd)

    def read_all() -> None:
        # The reader owns rfd through completion and closes it itself (PR-gate #708 obj 7).
        try:
            while True:
                chunk = os.read(rfd, 65536)
                if not chunk:
                    st.eof = True
                    return
                st.feed(chunk)
        except Exception:
            st.failed = True
        finally:
            with contextlib.suppress(OSError):
                os.close(rfd)

    reader = threading.Thread(target=read_all, daemon=True)
    reader.start()
    out["captured"] = 0
    try:
        yield out
    finally:
        os.dup2(saved, 2)
        os.close(saved)
        reader.join(timeout=10)
        out["count"] = st.count
        out["bytes"] = st.nbytes  # a length only: shows the channel carried output
        # Captured only on a clean EOF: a reader failure or an unfinished reader is unobserved.
        out["captured"] = int(st.eof and not st.failed and not reader.is_alive())


def main_m9h(worktree: Path, runs: int = 20, child_runs: int = 5) -> None:
    """M-9h E1..E4 and E6 (msg-12281 as amended by msg-12283..12289, go msg-12290).

    E1/E2 per run from the capture; E3 = unchanged P5 ``runs`` times through the launcher with
    the job termination; E4 = P5-child ``child_runs`` times plus one control run whose child
    exits on its own (must not count as a pass); E6 = normal end WITHOUT the launcher, observing
    whether a background child survives (observation only, msg-12285 Obj-31-1). A run is never
    re-run to replace it. Windows + csc only.
    """
    import claude_agent_sdk
    import m9h_launcher_harness as lh
    from m9h_job_session import CAPTURE, JobKiller, LauncherTrial

    m9e = worktree / ".m9e"
    m9e.mkdir(exist_ok=True)
    build = m9e / "m9h-build"
    build.mkdir(exist_ok=True)
    exe = lh.build_launcher(build)
    target = str(Path(claude_agent_sdk.__file__).parent / "_bundled" / "claude.exe")
    marker = "ghp_" + secrets.token_hex(16)
    for n, v in zip(("major", "minor", "patch"), sdk_version.split(".")[:3], strict=True):
        emit(f"sdk_version_{n}", int(v))
    for n, v in zip(("major", "minor", "patch"), __cli_version__.split(".")[:3], strict=True):
        emit(f"cli_version_{n}", int(v))
    end = Step("text")
    needles, keeps, p1_steps = p1_setup(worktree)
    p1_cases(worktree, marker, needles, keeps, p1_steps, end, prefix="m9h_p1")

    def emit_bg(prefix: str, seen: dict[str, int]) -> None:
        # -1 = unobserved (the capture did not finish), never folded into "did not appear"
        emit(f"{prefix}_stderr_bg_stopped", seen.get("count", 0) if seen.get("captured") else -1)
        emit(f"{prefix}_stderr_fd2_bytes", seen.get("bytes", -1))

    def one(prefix: str, child: str = "") -> tuple[bool, int, dict[str, Any]]:
        seen: dict[str, int] = {}
        with fd2_text_count(BG_STOPPED_TEXT, seen):
            res = one_run(prefix, child)
        emit_bg(prefix, seen)
        return res

    def one_run(prefix: str, child: str = "") -> tuple[bool, int, dict[str, Any]]:
        trial = LauncherTrial(m9e)
        k = JobKiller(trial)
        diag: dict[str, Any] = {}
        obs: dict[str, Any] = {}
        out = p5_case(
            worktree,
            marker,
            needles,
            p1_steps["read"],
            end,
            diag=diag,
            killer=k,
            cli_path=str(exe),
            extra_env=trial.env(target),
            child=child,
            child_obs=obs,
        )
        est, verdict = m9g2_run(prefix, out, diag, k)
        emit(f"{prefix}_k_capture_m9h", CAPTURE.get(k.capture_fail, 99))
        emit(f"{prefix}_e1_job_before_spawn", k.job_before_spawn)
        emit(f"{prefix}_e1_cli_in_job", k.cli_in_job)
        emit(f"{prefix}_e1_launcher_in_job", k.launcher_in_job)
        emit(f"{prefix}_e1_launcher_parent_is_self", k.launcher_parent_is_self)
        emit(f"{prefix}_e1_launcher_is_launcher_exe", k.launcher_is_launcher_exe)
        emit(f"{prefix}_e1_cli_parent_is_launcher", k.cli_parent_is_launcher)
        emit(f"{prefix}_e2_accepted", k.accepted)
        emit(f"{prefix}_k_cli_exit_seen", k.cli_exit_seen)
        emit(f"{prefix}_k_job_active_after", k.job_active_after)
        return est, verdict, obs

    emit("m9h_e3_runs", runs)
    rows: list[tuple[bool, int]] = []
    for i in range(1, runs + 1):
        est, v, _o = one(f"m9h_e3_r{i}")
        rows.append((est, v))
    emit("m9h_e3_established_runs", sum(1 for est, _v in rows if est))
    emit("m9h_e3_p5_pass_runs", sum(1 for _e, v in rows if v == 1))
    emit("m9h_e3_eval", evaluate(rows, runs))

    emit("m9h_e4_runs", child_runs)
    passes = 0
    for i in range(1, child_runs + 1):
        est, v, o = one(f"m9h_e4_r{i}", child="sleep")
        for key in ("ready", "handle_opened", "alive_before_cancel", "in_job", "child_ended"):
            emit(f"m9h_e4_r{i}_child_{key}", int(o.get(key, 0)))
        emit(f"m9h_e4_r{i}_child_job_active", int(o.get("job_active", -1)))
        ok = child_pass(est, v, o)
        passes += ok
        emit(f"m9h_e4_r{i}_pass", ok)
    emit("m9h_e4_pass_runs", passes)
    est, v, o = one("m9h_e4_control", child="exit")
    emit("m9h_e4_control_alive_before_cancel", int(o.get("alive_before_cancel", 0)))
    # The negative control is valid only when its self-exit before the cancel was established
    # on a retained handle; otherwise it is unestablished (-1), never a successful control.
    ctl_ok = control_established(o)
    emit("m9h_e4_control_self_exit", int(o.get("self_exit", -1)))
    emit("m9h_e4_control_established", ctl_ok)
    emit("m9h_e4_control_counted_as_pass", child_pass(est, v, o) if ctl_ok else -1)

    emit("m9h_e6_runs", 3)
    for i in range(1, 4):
        # A fresh path per trial, so an earlier run's child cannot match (round 3 obj 1).
        pidfile = m9e / f"e6-child-{i}-{secrets.token_hex(4)}.pid"
        with contextlib.suppress(FileNotFoundError):
            pidfile.unlink()
        seen: dict[str, int] = {}
        watch = ChildWatch(pidfile).start()
        try:
            with fd2_text_count(BG_STOPPED_TEXT, seen):
                r = run_case(
                    worktree,
                    marker,
                    [bg_child_step(pidfile, "sleep"), end],
                    lambda lg: hooks_with(lg, marker),
                )
        finally:
            watch.stop()
        # E6 runs with the SDK stderr callback, so the CLI's text arrives there, not on fd 2
        seen["count"] = seen.get("count", 0) + r.stderr_bg_stopped
        emit_bg(f"m9h_e6_r{i}", seen)
        emit(f"m9h_e6_r{i}_session_timed_out", r.timed_out)
        emit(f"m9h_e6_r{i}_child_ready", pidfile.exists())
        # Survival is a normal-end observation only when the session completed normally and the
        # child's identity was retained during the session (ChildWatch); otherwise -1.
        normal_end = session_normal_end(r)
        emit(f"m9h_e6_r{i}_session_normal_end", normal_end)
        emit(f"m9h_e6_r{i}_child_identity", int(watch.proc is not None))
        if normal_end and watch.proc is not None:
            time.sleep(3)
        emit(f"m9h_e6_r{i}_child_survives_normal_end", e6_survival(normal_end, watch))
        # No cleanup by PID: a reused PID or a substituted pid file would point the kill at an
        # unrelated process. The sleeper is bounded (bg_child_step "sleep" = 120 s) and expires.
    emit("status_ok", 1)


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
    needles, keeps, p1_steps = p1_setup(worktree)
    p1_cases(worktree, marker, needles, keeps, p1_steps, end)
    tok, (rel, sha) = needles[1], keeps[:2]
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

    p5_out = p5_case(worktree, marker, needles, p1_steps["read"], end)
    emit_p5("p5", p5_out)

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
        if sys.argv[2:3] == ["m9g"]:
            main_m9g(Path(sys.argv[1]).resolve())
        elif sys.argv[2:3] == ["m9g2"]:
            main_m9g2(Path(sys.argv[1]).resolve())
        elif sys.argv[2:3] == ["m9h"]:
            n = [int(x) for x in sys.argv[3:5]] or [20, 5]
            main_m9h(Path(sys.argv[1]).resolve(), *n)
        else:
            main(Path(sys.argv[1]).resolve())
    finally:
        sys.stdout.write("".join(line + "\n" for line in OUT))
        sys.stdout.flush()
