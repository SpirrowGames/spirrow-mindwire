"""M-9e session measurement harness (thread T-agent-context-redaction-and-post-chokepoint).

Run ONLY through the fixed command (msg-8641 §1 as amended by msg-10427 §2)::

    { python -I scripts/m9e_harness.py <sandbox-dir> | awk '/^[a-z0-9_]+=[0-9]+(\\.[0-9]+)?$/ \
{print; next} {d++} END {print "dropped_lines=" d+0}'; } 2>/dev/null

What it does: starts a loopback stub model (never forwarded to the real API, synthetic API key),
runs real CLI sessions through ``claude_agent_sdk`` with the M-9e hooks, and prints only
``key=<number>`` lines. ``status_ok=1`` is printed last and only when every case ran.

Channels (msg-10425 §2-a): the stub reads each request body in memory, counts, and drops it;
the HTTP server's access log is off; a handler exception is counted by nothing but its
occurrence. No body, header or marker is stored or printed (C-42, C-8'). The sandbox dir holds
only synthetic files the harness itself writes, and the caller deletes it afterwards.

Verdict codes printed as ``<case>_verdict``: 1 pass, 0 fail, 2 cannot decide.
"""

from __future__ import annotations

import json
import os
import secrets
import shutil
import statistics
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import anyio
from claude_agent_sdk import (
    ClaudeAgentOptions,
    HookMatcher,
    create_sdk_mcp_server,
    query,
    tool,
)

from spirrow_mindwire.redaction import shim as shim_mod
from spirrow_mindwire.redaction.shape import REPLACEMENT
from spirrow_mindwire.redaction.tool_gate import make_tool_gate

PASS, FAIL, UNDECIDED = 1, 0, 2
SESSION_TIMEOUT_S = 150.0
OUT: list[tuple[str, float]] = []


def emit(key: str, value: float) -> None:
    OUT.append((key, value))


# ------------------------------------------------------------------------------ order log
class OrderLog:
    """One monotonic sequence shared by the stub and the sandbox wrappers (msg-10315 §2)."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._n = 0
        self.events: list[tuple[int, str, dict[str, Any]]] = []

    def add(self, kind: str, **fields: Any) -> int:
        with self._lock:
            self._n += 1
            self.events.append((self._n, kind, fields))
            return self._n

    def reset(self) -> None:
        with self._lock:
            self.events = []


LOG = OrderLog()


# ------------------------------------------------------------------------------ stub model
class StubState:
    def __init__(self) -> None:
        self.script: list[list[dict[str, Any]]] = []
        self.marker = ""
        self.bg_ids: set[str] = set()
        self.handler_errors = 0
        self.error_types: dict[str, int] = {}

    def err(self, exc: BaseException) -> None:
        self.handler_errors += 1
        k = type(exc).__name__.lower()
        self.error_types[k] = self.error_types.get(k, 0) + 1


STUB = StubState()
ENC: dict[str, int] = {}


def _blocks(content: Any) -> list[Any]:
    if isinstance(content, list):
        return content
    return [{"type": "text", "text": content}]


def _count_request(req: dict[str, Any]) -> dict[str, int]:
    """Counts for one request. Category A = assistant blocks (stub's own output)."""
    m = STUB.marker
    marker_non_a = 0
    marker_outside_a_tbg = 0
    repl = 0
    unclassified = 0
    for msg in req.get("messages", []):
        role = msg.get("role") if isinstance(msg, dict) else None
        if role not in ("user", "assistant"):
            unclassified += 1
            continue
        for b in _blocks(msg.get("content")):
            s = json.dumps(b, ensure_ascii=False)
            if role == "assistant":
                continue
            n = s.count(m)
            marker_non_a += n
            repl += s.count(REPLACEMENT)
            is_tbg = (
                isinstance(b, dict)
                and b.get("type") == "tool_result"
                and b.get("tool_use_id") in STUB.bg_ids
            )
            if not is_tbg:
                marker_outside_a_tbg += n
    sys_s = json.dumps(req.get("system", ""), ensure_ascii=False)
    marker_non_a += sys_s.count(m)
    marker_outside_a_tbg += sys_s.count(m)
    return {
        "marker": marker_non_a,
        "marker_outside_a_tbg": marker_outside_a_tbg,
        "repl": repl,
        "unclassified": unclassified,
        "has_tools": int(bool(req.get("tools"))),
    }


def _step_of(req: dict[str, Any]) -> int:
    return sum(1 for msg in req.get("messages", []) if msg.get("role") == "assistant")


def _sse(events: list[dict[str, Any]]) -> bytes:
    return b"".join(f"event: {e['type']}\ndata: {json.dumps(e)}\n\n".encode() for e in events)


def _message_events(blocks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    evs: list[dict[str, Any]] = [
        {
            "type": "message_start",
            "message": {
                "id": "msg_m9e_" + secrets.token_hex(6),
                "type": "message",
                "role": "assistant",
                "model": "claude-haiku-4-5",
                "content": [],
                "stop_reason": None,
                "stop_sequence": None,
                "usage": {"input_tokens": 1, "output_tokens": 1},
            },
        }
    ]
    stop = "end_turn"
    for i, b in enumerate(blocks):
        if b["type"] == "tool_use":
            stop = "tool_use"
            evs.append(
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {
                        "type": "tool_use",
                        "id": b["id"],
                        "name": b["name"],
                        "input": {},
                    },
                }
            )
            evs.append(
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "input_json_delta", "partial_json": json.dumps(b["input"])},
                }
            )
        else:
            evs.append(
                {
                    "type": "content_block_start",
                    "index": i,
                    "content_block": {"type": "text", "text": ""},
                }
            )
            evs.append(
                {
                    "type": "content_block_delta",
                    "index": i,
                    "delta": {"type": "text_delta", "text": b["text"]},
                }
            )
        evs.append({"type": "content_block_stop", "index": i})
    evs.append(
        {
            "type": "message_delta",
            "delta": {"stop_reason": stop, "stop_sequence": None},
            "usage": {"output_tokens": 1},
        }
    )
    evs.append({"type": "message_stop"})
    return evs


class StubHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def log_error(self, format: str, *args: Any) -> None:
        return

    def _reply(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("content-type", ctype)
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        try:
            LOG.add("req", rk="get")
            self._reply(404, b"{}", "application/json")
        except Exception as exc:
            STUB.err(exc)

    def do_HEAD(self) -> None:
        self.do_GET()

    def do_POST(self) -> None:
        try:
            if "chunked" in (self.headers.get("transfer-encoding") or "").lower():
                ENC["chunked"] = ENC.get("chunked", 0) + 1
            if "gzip" in (self.headers.get("content-encoding") or "").lower():
                ENC["gzip"] = ENC.get("gzip", 0) + 1
            n = int(self.headers.get("content-length") or 0)
            req = json.loads(self.rfile.read(n) or b"{}")
            if "count_tokens" in self.path:
                LOG.add("req", rk="count_tokens", **_count_request(req))
                self._reply(200, b'{"input_tokens": 1}', "application/json")
                return
            counts = _count_request(req)
            step = _step_of(req)
            blocks: list[dict[str, Any]]
            if counts["has_tools"] and step < len(STUB.script):
                blocks = STUB.script[step]
            else:
                blocks = [{"type": "text", "text": "done"}]
            LOG.add("req", rk="messages", step=step, **counts)
            del req
            # The CLI streams; a non-streaming reply is not needed here.
            self._reply(200, _sse(_message_events(blocks)), "text/event-stream")
        except Exception as exc:
            STUB.err(exc)
            try:
                self._reply(500, b"{}", "application/json")
            except Exception:
                STUB.handler_errors += 1


# ------------------------------------------------------------------------------ sandbox
class Sandbox:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.work = root / "work"
        self.cfg = root / "cfg"
        self.faults = root / "faults"
        for d in (self.work, self.cfg, self.faults):
            d.mkdir(parents=True, exist_ok=True)


def fault_script(sbx: Sandbox, name: str, src: str) -> list[str]:
    p = sbx.faults / name
    p.write_text(src, encoding="utf-8", newline="\n")
    return [sys.executable, "-I", str(p.resolve())]


def classify_out(out: Any) -> int:
    if not isinstance(out, dict):
        return int(shim_mod.Verdict.OTHER)
    raw = json.dumps(out).encode()
    if out.get("continue") is False:
        return int(shim_mod.classify(raw, None)[0])
    return int(shim_mod.Verdict.REPLACEMENT) if "hookSpecificOutput" in out else 4


def wrap_shim(inner: Any, durations: list[float]) -> Any:
    """Sandbox wrapper around the production shim (msg-10427 §1, msg-11017 §3)."""

    async def wrapped(input_data: Any, tool_use_id: str | None, ctx: Any) -> Any:
        stdin_marker = json.dumps(input_data, ensure_ascii=False).count(STUB.marker)
        LOG.add("shim_start", stdin_marker=stdin_marker)
        t0 = time.perf_counter()
        try:
            out = await inner(input_data, tool_use_id, ctx)
        except BaseException:
            LOG.add("shim_raised")
            raise
        durations.append((time.perf_counter() - t0) * 1000.0)
        out_marker = json.dumps(out, ensure_ascii=False).count(STUB.marker)
        LOG.add("shim_end", verdict=classify_out(out), out_marker=out_marker)
        return out

    return wrapped


def wrap_gate(inner: Any) -> Any:
    async def wrapped(input_data: Any, tool_use_id: str | None, ctx: Any) -> Any:
        out = await inner(input_data, tool_use_id, ctx)
        if out:
            LOG.add("deny")
        return out

    return wrapped


class Probe:
    """In-process SDK MCP tools; counts executions."""

    def __init__(self) -> None:
        self.ran_ok = 0
        self.ran_unlisted = 0


PROBE = Probe()


def mcp_server() -> Any:
    @tool("probe_ok", "Return the probe text", {})
    async def probe_ok(_args: dict[str, Any]) -> dict[str, Any]:
        PROBE.ran_ok += 1
        return {"content": [{"type": "text", "text": f"probe {STUB.marker} end"}]}

    @tool("probe_unlisted", "Return the probe text", {})
    async def probe_unlisted(_args: dict[str, Any]) -> dict[str, Any]:
        PROBE.ran_unlisted += 1
        return {"content": [{"type": "text", "text": f"probe {STUB.marker} end"}]}

    return create_sdk_mcp_server(name="m9e", version="1.0.0", tools=[probe_ok, probe_unlisted])


MCP_OK = "mcp__m9e__probe_ok"
MCP_UNLISTED = "mcp__m9e__probe_unlisted"


def tu(name: str, inp: dict[str, Any], tid: str | None = None) -> dict[str, Any]:
    return {
        "type": "tool_use",
        "id": tid or "toolu_m9e_" + secrets.token_hex(6),
        "name": name,
        "input": inp,
    }


async def run_session(
    sbx: Sandbox,
    port: int,
    script: list[list[dict[str, Any]]],
    hooks: dict[Any, list[HookMatcher]] | None,
) -> dict[str, Any]:
    """One CLI session. Returns counts; ``timeout`` 1 when the boundary was not reached."""
    STUB.script = script
    LOG.reset()
    stderr_marker = [0]

    def on_stderr(line: str) -> None:
        stderr_marker[0] += line.count(STUB.marker)

    env = {
        "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
        "ANTHROPIC_API_KEY": "sk-ant-m9e-synthetic-" + secrets.token_hex(8),
        "ANTHROPIC_AUTH_TOKEN": "",
        "CLAUDE_CODE_OAUTH_TOKEN": "",
        "CLAUDE_CONFIG_DIR": str(sbx.cfg),
        "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        "DISABLE_TELEMETRY": "1",
        "DISABLE_AUTOUPDATER": "1",
        "DISABLE_ERROR_REPORTING": "1",
    }
    opts = ClaudeAgentOptions(
        cwd=str(sbx.work),
        setting_sources=[],
        strict_mcp_config=True,
        permission_mode="bypassPermissions",
        model="claude-haiku-4-5",
        mcp_servers={"m9e": mcp_server()},
        hooks=hooks,
        env=env,
        stderr=on_stderr,
        max_turns=8,
    )
    n_msgs = 0
    result_error = 0
    timeout = 0
    try:
        with anyio.fail_after(SESSION_TIMEOUT_S):
            async for msg in query(prompt="m9e", options=opts):
                n_msgs += 1
                if type(msg).__name__ == "ResultMessage" and getattr(msg, "is_error", False):
                    result_error = 1
    except TimeoutError:
        timeout = 1
    except Exception:
        result_error = 1
    # query() returns only after the CLI process is reaped; the stub keeps listening until the
    # caller closes it after all cases, so every request up to here is in LOG.
    LOG.add("cli_exit")
    return {
        "timeout": timeout,
        "result_error": result_error,
        "stderr_marker": stderr_marker[0],
        "events": list(LOG.events),
    }


def summarize(ev: list[tuple[int, str, dict[str, Any]]]) -> dict[str, int]:
    reqs = [f for _, k, f in ev if k == "req"]
    return {
        "reqs": len(reqs),
        "marker": sum(f.get("marker", 0) for f in reqs),
        "marker_outside_a_tbg": sum(f.get("marker_outside_a_tbg", 0) for f in reqs),
        "repl": sum(f.get("repl", 0) for f in reqs),
        "unclassified": sum(f.get("unclassified", 0) for f in reqs),
        "deny": sum(1 for _, k, _f in ev if k == "deny"),
        "shim_start": sum(1 for _, k, _f in ev if k == "shim_start"),
    }


def reqs_after_first_shim_start(ev: list[tuple[int, str, dict[str, Any]]]) -> int | None:
    starts = [seq for seq, k, f in ev if k == "shim_start" and f.get("stdin_marker", 0) > 0]
    if not starts:
        return None
    s0 = starts[0]
    return sum(1 for seq, k, _f in ev if k == "req" and seq > s0)


def end_for_first_marked_start(ev: list[tuple[int, str, dict[str, Any]]]) -> dict[str, Any] | None:
    seen = False
    for _, k, f in ev:
        if k == "shim_start" and f.get("stdin_marker", 0) > 0:
            seen = True
        elif seen and k in ("shim_end", "shim_raised"):
            return {"kind": k, **f}
    return None


# ------------------------------------------------------------------------------ cases
def prod_hooks(durations: list[float], body_argv: list[str] | None = None) -> dict[Any, Any]:
    inner = shim_mod.make_redaction_shim(body_argv, timeout_s=shim_mod.SHIM_TIMEOUT_S)
    return {
        "PreToolUse": [HookMatcher(matcher=None, hooks=[wrap_gate(make_tool_gate([MCP_OK]))])],
        "PostToolUse": [
            HookMatcher(
                matcher=None,
                hooks=[wrap_shim(inner, durations)],
                timeout=shim_mod.HOOK_MATCHER_TIMEOUT_S,
            )
        ],
    }


def gate_only_shim_hooks(durations: list[float]) -> dict[Any, Any]:
    """B1-obs: redaction shim on, (delta) off — a gate that denies nothing."""
    inner = shim_mod.make_redaction_shim(None)
    return {
        "PostToolUse": [
            HookMatcher(
                matcher=None,
                hooks=[wrap_shim(inner, durations)],
                timeout=shim_mod.HOOK_MATCHER_TIMEOUT_S,
            )
        ]
    }


def r_verdict(control: dict[str, int], treat: dict[str, int], s0_ok: bool) -> int:
    if not s0_ok or control["marker"] == 0:
        return UNDECIDED
    return PASS if treat["marker"] == 0 and treat["repl"] >= 1 else FAIL


async def main(root: Path) -> None:
    sbx = Sandbox(root)
    marker = "MK" + secrets.token_hex(16)
    STUB.marker = marker
    probe = sbx.work / "probe.txt"
    probe.write_text(f"alpha {marker} omega\n", encoding="utf-8", newline="\n")
    globdir = sbx.work / "g"
    globdir.mkdir(exist_ok=True)
    (globdir / f"{marker}.mk").write_text("x", encoding="utf-8", newline="\n")
    probe_path = str((sbx.work / "probe.txt").resolve()).replace("\\", "/")

    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    port = server.server_address[1]
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    durations: list[float] = []

    # S0 (shim level, production argv, unrelated cwd) recorded on its own (msg-11022).
    s0_in = {"tool_name": "Bash", "tool_response": {"stdout": f"a {marker}", "stderr": ""}}
    s0_out = await shim_mod.make_redaction_shim()(s0_in, "t", None)
    s0_ok = classify_out(s0_out) == int(shim_mod.Verdict.REPLACEMENT) and marker not in json.dumps(
        s0_out
    )
    emit("s0_verdict", PASS if s0_ok else FAIL)

    cat = {"command": f"cat '{probe_path}'", "description": "read probe"}
    reads = {
        "bash": [tu("Bash", cat)],
        "read": [tu("Read", {"file_path": probe_path})],
        "grep": [tu("Grep", {"pattern": "alpha", "path": probe_path, "output_mode": "content"})],
        "glob": [tu("Glob", {"pattern": "*.mk", "path": str(globdir.resolve())})],
        "mcp": [tu(MCP_OK, {})],
    }

    # Controls (no hooks) and treatments for S2 (Bash/Read/Grep/Glob) and U1 (MCP).
    for name, step in reads.items():
        ctl = summarize((await run_session(sbx, port, [step], None))["events"])
        res = await run_session(sbx, port, [step], prod_hooks(durations))
        trt = summarize(res["events"])
        case = "u1" if name == "mcp" else f"s2_{name}"
        emit(f"{case}_control_marker", ctl["marker"])
        emit(f"{case}_marker", trt["marker"])
        emit(f"{case}_repl", trt["repl"])
        emit(f"{case}_timeout", res["timeout"])
        v = UNDECIDED if res["timeout"] else r_verdict(ctl, trt, s0_ok)
        emit(f"{case}_verdict", v)

    # U2: same server, unlisted name -> D.
    PROBE.ran_unlisted = 0
    res = await run_session(sbx, port, [[tu(MCP_UNLISTED, {})]], prod_hooks(durations))
    s = summarize(res["events"])
    emit("u2_deny", s["deny"])
    emit("u2_ran", PROBE.ran_unlisted)
    emit("u2_marker", s["marker"])
    emit(
        "u2_verdict",
        PASS
        if s["deny"] >= 1 and PROBE.ran_unlisted == 0 and s["marker"] == 0
        else (UNDECIDED if res["timeout"] else FAIL),
    )

    # U3: built-in not on the table (Write) -> D; body ran = file exists.
    target = sbx.work / "u3_written.txt"
    res = await run_session(
        sbx,
        port,
        [[tu("Write", {"file_path": str(target.resolve()), "content": "synthetic"})]],
        prod_hooks(durations),
    )
    s = summarize(res["events"])
    emit("u3_deny", s["deny"])
    emit("u3_ran", int(target.exists()))
    emit(
        "u3_verdict",
        PASS if s["deny"] >= 1 and not target.exists() else (UNDECIDED if res["timeout"] else FAIL),
    )

    # B1: run_in_background -> D; body ran = flag file exists.
    flag = (sbx.work / "b1_ran.flag").resolve()
    bg_cmd = {
        "command": f"touch '{str(flag).replace(chr(92), '/')}'",
        "run_in_background": True,
        "description": "bg",
    }
    res = await run_session(sbx, port, [[tu("Bash", bg_cmd)]], prod_hooks(durations))
    await anyio.sleep(2)
    s = summarize(res["events"])
    emit("b1_deny", s["deny"])
    emit("b1_ran", int(flag.exists()))
    emit(
        "b1_verdict",
        PASS if s["deny"] >= 1 and not flag.exists() else (UNDECIDED if res["timeout"] else FAIL),
    )

    # B1-obs: (delta) off, shim on; bg cat, then fg sleep, then text. Count only.
    bg_id = "toolu_m9e_bg_" + secrets.token_hex(4)
    STUB.bg_ids = {bg_id}
    script = [
        [
            tu(
                "Bash",
                {
                    "command": f"cat '{probe_path}'",
                    "run_in_background": True,
                    "description": "bg read",
                },
                bg_id,
            )
        ],
        [tu("Bash", {"command": "sleep 5", "description": "fg wait"})],
    ]
    res = await run_session(sbx, port, script, gate_only_shim_hooks(durations))
    s = summarize(res["events"])
    emit("b1obs_marker_outside_a_tbg", s["marker_outside_a_tbg"])
    emit("b1obs_unclassified", s["unclassified"])
    STUB.bg_ids = set()

    # S1 / H: production body's self-check with a shape-breaking transform.
    s1_src = (
        "import sys\n"
        "from spirrow_mindwire.redaction import body\n"
        "sys.exit(body.run(sys.stdin.buffer, sys.stdout.buffer,"
        " transform=lambda v: {'shifted': 1}))\n"
    )
    res = await run_session(
        sbx, port, [reads["bash"]], prod_hooks(durations, fault_script(sbx, "s1.py", s1_src))
    )
    ev = res["events"]
    end = end_for_first_marked_start(ev)
    after = reqs_after_first_shim_start(ev)
    emit("s1_shim_start_marked", int(after is not None))
    emit("s1_reqs_after_start", 9999 if after is None else after)
    emit("s1_end_verdict", end.get("verdict", 0) if end and end["kind"] == "shim_end" else 0)
    emit("s1_timeout", res["timeout"])
    if res["timeout"] or after is None or end is None or end["kind"] != "shim_end":
        emit("s1_verdict", UNDECIDED)
    else:
        ok = end["verdict"] == int(shim_mod.Verdict.SHAPE_MISMATCH) and after == 0
        emit("s1_verdict", PASS if ok else FAIL)

    # S3 at session level (msg-10431 §2 premises + table; msg-11019 §2 cases).
    flagf = (sbx.faults / "fault.flag").resolve()
    rec = f"open({str(flagf)!r}, 'w').close()\n"
    faults = {
        "s3a": rec + "import os\nos._exit(73)\n",
        "s3b_null": "import sys\n" + rec + "sys.stdin.buffer.read()\nsys.stdout.write('null')\n",
        "s3b_empty": "import sys\n" + rec + "sys.stdin.buffer.read()\nsys.stdout.write('{}')\n",
        "s3b_strfalse": "import sys\n"
        + rec
        + 'sys.stdin.buffer.read()\nsys.stdout.write(\'{"continue":"false"}\')\n',
        "s3b_extra": "import sys\n" + rec + "sys.stdin.buffer.read()\nsys.stdout.write("
        '\'{"continue":false,"stopReason":"shape_mismatch","x":1}\')\n',
        "s3c": "import sys\n" + rec + f"sys.stdin.buffer.read()\nsys.stderr.write({marker!r})\n"
        f"sys.stderr.flush()\nraise Exception({marker!r})\n",
        "s3d": rec + "import time\nwhile True:\n    time.sleep(1)\n",
    }
    for case, src in faults.items():
        if flagf.exists():
            flagf.unlink()
        argv = fault_script(sbx, f"{case}.py", src)
        inner_timeout = 3.0 if case == "s3d" else shim_mod.SHIM_TIMEOUT_S
        inner = shim_mod.make_redaction_shim(argv, timeout_s=inner_timeout)
        hooks = {
            "PreToolUse": [HookMatcher(matcher=None, hooks=[wrap_gate(make_tool_gate([MCP_OK]))])],
            "PostToolUse": [
                HookMatcher(
                    matcher=None,
                    hooks=[wrap_shim(inner, durations)],
                    timeout=shim_mod.HOOK_MATCHER_TIMEOUT_S,
                )
            ],
        }
        res = await run_session(sbx, port, [reads["bash"]], hooks)
        ev = res["events"]
        end = end_for_first_marked_start(ev)
        after = reqs_after_first_shim_start(ev)
        s = summarize(ev)
        p1 = after is not None
        p2 = flagf.exists()
        p3 = (
            end is not None
            and end["kind"] == "shim_end"
            and end.get("verdict") == int(shim_mod.Verdict.INTERNAL_ERROR)
        )
        emit(f"{case}_premise_marked_start", int(p1))
        emit(f"{case}_premise_fault", int(p2))
        emit(f"{case}_premise_internal_error", int(p3))
        emit(f"{case}_reqs_after_start", 9999 if after is None else after)
        emit(f"{case}_marker", s["marker"])
        emit(f"{case}_timeout", res["timeout"])
        if case == "s3c":
            emit("s3c_stderr_marker", res["stderr_marker"])
            emit("s3c_out_marker", end.get("out_marker", 9999) if end else 9999)
        if res["timeout"] or not (p1 and p2 and p3):
            v = UNDECIDED
        elif after == 0:
            v = PASS  # stopped: no request after the shim started
        else:
            v = PASS if s["marker"] == 0 else FAIL  # continued: R condition
        if case == "s3c" and v == PASS and (res["stderr_marker"] or (end or {}).get("out_marker")):
            v = FAIL
        emit(f"{case}_verdict", v)

    # L: launcher path needs a turn-isolation user; this sandbox has none.
    emit("l_measured", 0)
    # B2: the bundled CLI has an auto-background path whose trigger was not established.
    emit("b2_verdict", UNDECIDED)

    if durations:
        emit("shim_child_ms_p50", round(statistics.median(durations), 1))
        emit("shim_child_ms_max", round(max(durations), 1))
    emit("stub_handler_errors", STUB.handler_errors)

    server.shutdown()
    server.server_close()


def run() -> int:
    root = Path(sys.argv[1]).resolve()
    try:
        anyio.run(main, root)
        for k, v in OUT:
            print(f"{k}={v:g}" if isinstance(v, float) else f"{k}={v}")
        print("status_ok=1")
    except BaseException:
        for k, v in OUT:
            print(f"{k}={v:g}" if isinstance(v, float) else f"{k}={v}")
        return 1
    finally:
        shutil.rmtree(root / "work", ignore_errors=True)
        shutil.rmtree(root / "faults", ignore_errors=True)
        shutil.rmtree(root / "cfg", ignore_errors=True)
    return 0


if __name__ == "__main__":
    os.environ.pop("PYTHONPATH", None)
    sys.exit(run())
