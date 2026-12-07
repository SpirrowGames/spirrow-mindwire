"""``SessionStart`` / ``SessionEnd`` hook: declare an interactive session (``source=hook``).

Run by Claude Code as ``"<abs python>" -m spirrow_mindwire.hooks.session_declare`` (written by
``mindwire hooks install``). The hook input JSON arrives on stdin.

What it sends (Magickit ``session_declare``, contract read from magickit
``src/magickit/mcp/tools/agent_session.py`` and Conclair
``src/spirrow_conclair/services/agent_session.py``):

* ``SessionStart`` -> ``kind=start``. On an existing hook row Conclair clears ``ended_at`` /
  ``end_reason`` (rule 5, D7), so a ``resume`` / ``compact`` re-declaration withdraws an
  earlier end; with the same ``session_id`` it adds no row (D3).
* ``SessionEnd`` -> ``kind=end`` with ``end_reason`` = the hook's ``reason``.
* Fixed columns are sent identically on every call (Conclair compares ``None`` like any other
  value): ``project`` / ``identity`` from env only (D4: never guessed), ``embodiment`` =
  ``terminal_coding_agent`` (ADR-2026-05-29-12 enum), ``host`` = this host name,
  ``instance_id`` / ``thread_id`` = null. ``started_at`` is never sent, so a re-declaration
  cannot hit ``started_at: immutable``.

D5: the hook never stops the session. Every failure of the push — missing env, transport,
any non-``declared`` status, a timeout — is one line in the local log and exit 0. Only a
failure *before this code runs* (interpreter gone, package missing) exits non-zero; that is
D8's loud failure. Pinned by ``tests/test_hooks_session_declare.py::test_push_failure_exits_zero``.

Chatroom producer note: this posts into no chatroom thread. Its reader is the board
(``session_list``); when the push fails the fallback surface is the local log
(``MINDWIRE_HOOK_LOG``, default ``~/.mindwire/session_declare_hook.log``), and the board shows
the session as absent.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import socket
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

TOOL_DECLARE = "session_declare"
TOOL_LIST = "session_list"
SOURCE_HOOK = "hook"
#: ADR-2026-05-29-12: Claude Code is a terminal coding agent; no new value is introduced.
EMBODIMENT = "terminal_coding_agent"
ENV_URL = "MINDWIRE_MAGICKIT_MCP_URL"
ENV_PROJECT = "MINDWIRE_PROJECT"
ENV_IDENTITY = "MINDWIRE_IDENTITY"
ENV_LOG = "MINDWIRE_HOOK_LOG"
#: Below Claude Code's own 5 s hook timeout, so a slow push is logged rather than killed.
PUSH_TIMEOUT_S = 4.0


class ToolCaller(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


def _env(environ: Mapping[str, str], name: str) -> str | None:
    """An env value, or ``None`` when unset or blank (Magickit refuses ``""``)."""
    value = environ.get(name)
    if value is None or not value.strip():
        return None
    return value.strip()


def log_path(environ: Mapping[str, str]) -> Path:
    raw = _env(environ, ENV_LOG)
    return Path(raw) if raw else Path.home() / ".mindwire" / "session_declare_hook.log"


def _log(environ: Mapping[str, str], line: str) -> None:
    """Append one line to the local log. A log that cannot be written is dropped (D5)."""
    try:
        path = log_path(environ)
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        with path.open("a", encoding="utf-8") as fh:
            fh.write(f"{stamp} {line}\n")
    except OSError:
        pass


def build_args(
    hook_input: Mapping[str, Any], environ: Mapping[str, str], host: str
) -> dict[str, Any] | None:
    """The ``session_declare`` arguments for one hook input, or ``None`` if not ours to send."""
    event = hook_input.get("hook_event_name")
    uuid = hook_input.get("session_id")
    project = _env(environ, ENV_PROJECT)
    if event not in ("SessionStart", "SessionEnd") or not isinstance(uuid, str) or not uuid:
        return None
    if project is None:
        return None
    transcript = hook_input.get("transcript_path")
    args: dict[str, Any] = {
        "kind": "start" if event == "SessionStart" else "end",
        "cc_session_uuid": uuid,
        "project": project,
        "source": SOURCE_HOOK,
        "identity": _env(environ, ENV_IDENTITY),
        "embodiment": EMBODIMENT,
        "host": host or None,
        "transcript_path": transcript if isinstance(transcript, str) and transcript else None,
    }
    if event == "SessionEnd":
        reason = hook_input.get("reason")
        if isinstance(reason, str) and reason:
            args["end_reason"] = reason
    return args


def _status(payload: Any) -> str:
    if isinstance(payload, Mapping) and isinstance(payload.get("status"), str):
        return str(payload["status"])
    return "unreadable"


def _production_caller(url: str) -> ToolCaller:
    from ..magickit.client import StreamableHttpChatroomMcp

    return StreamableHttpChatroomMcp(url)


async def push(
    hook_input: Mapping[str, Any],
    environ: Mapping[str, str],
    *,
    host: str,
    caller_factory: Callable[[str], ToolCaller] = _production_caller,
    timeout_s: float = PUSH_TIMEOUT_S,
) -> str:
    """Send one declaration and return the line to log. Never raises (D5)."""
    event = hook_input.get("hook_event_name")
    uuid = hook_input.get("session_id")
    prefix = uuid[:8] if isinstance(uuid, str) else "-"
    head = f"event={event} uuid={prefix}"
    if event not in ("SessionStart", "SessionEnd"):
        return f"{head} skipped=not-a-session-event"
    if _env(environ, ENV_PROJECT) is None:
        return f"{head} skipped={ENV_PROJECT}-unset"
    args = build_args(hook_input, environ, host)
    if args is None:
        return f"{head} skipped=no-session-id"
    url = _env(environ, ENV_URL)
    if url is None:
        return f"{head} failed={ENV_URL}-unset"
    try:
        payload = await asyncio.wait_for(
            caller_factory(url).call_tool(TOOL_DECLARE, args), timeout=timeout_s
        )
    except Exception as exc:  # D5: any failure is a log line, never a stopped session
        return f"{head} failed=raised:{type(exc).__name__}"
    status = _status(payload)
    line = f"{head} kind={args['kind']} status={status}"
    if status == "conflict" and isinstance(payload, Mapping):
        line += f" field={payload.get('field')} reason={payload.get('reason')}"
    return line


def check(environ: Mapping[str, str]) -> list[str]:
    """``--check``: the import worked (we are running) and config resolves. Problems, or []."""
    problems = []
    if _env(environ, ENV_URL) is None:
        problems.append(f"{ENV_URL} is not set")
    if _env(environ, ENV_PROJECT) is None:
        problems.append(f"{ENV_PROJECT} is not set")
    return problems


async def probe_read(
    environ: Mapping[str, str],
    *,
    caller_factory: Callable[[str], ToolCaller] = _production_caller,
    timeout_s: float = 15.0,
) -> tuple[bool, str]:
    """``--read``: one ``session_list`` for the project. Writes nothing."""
    url = _env(environ, ENV_URL)
    project = _env(environ, ENV_PROJECT)
    if url is None or project is None:
        return False, "config does not resolve"
    try:
        payload = await asyncio.wait_for(
            caller_factory(url).call_tool(TOOL_LIST, {"project": project}), timeout=timeout_s
        )
    except Exception as exc:
        return False, f"session_list raised {type(exc).__name__}"
    status = _status(payload)
    return status == "listed", f"session_list status={status}"


def main(
    argv: Sequence[str] | None = None,
    *,
    stdin: Any = None,
    environ: Mapping[str, str] | None = None,
    caller_factory: Callable[[str], ToolCaller] = _production_caller,
) -> int:
    parser = argparse.ArgumentParser(prog="spirrow_mindwire.hooks.session_declare")
    parser.add_argument("--check", action="store_true", help="verify import + config; send nothing")
    parser.add_argument("--read", action="store_true", help="with --check: also one session_list")
    ns = parser.parse_args(argv)
    env = os.environ if environ is None else environ
    if ns.check:
        problems = check(env)
        for p in problems:
            print(f"session_declare --check: {p}", file=sys.stderr)
        if problems:
            return 1
        print("session_declare --check: ok (import and config resolve)")
        if ns.read:
            ok, detail = asyncio.run(probe_read(env, caller_factory=caller_factory))
            print(f"session_declare --read: {detail}", file=sys.stdout if ok else sys.stderr)
            return 0 if ok else 1
        return 0
    try:
        raw = (stdin if stdin is not None else sys.stdin).read()
        hook_input = json.loads(raw) if raw.strip() else {}
        if not isinstance(hook_input, dict):
            hook_input = {}
    except Exception as exc:
        _log(env, f"failed=unreadable-input:{type(exc).__name__}")
        return 0
    line = asyncio.run(
        push(hook_input, env, host=socket.gethostname(), caller_factory=caller_factory)
    )
    _log(env, line)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
