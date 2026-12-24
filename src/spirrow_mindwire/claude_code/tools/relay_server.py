"""In-process MCP server ``mindwire-relay``: design W's one tool, ``relay_report``.

Design: thread ``T-role-sessions-cannot-post-to-related-threads`` v0.8 to v0.10 (Bohr msg-13386,
msg-13388, msg-13559, msg-13658), Takahito's ruling A (msg-13501). Default off: nothing here is
built unless ``[turn.relay] enabled = true`` and the dispatched persona is in
``[turn.relay] personas`` — :func:`build_relay_mcp_server` returns ``None`` otherwise
(``tests/test_relay_server.py::test_server_not_built_when_off_or_other_persona``).

What the role sees: the arguments ``target`` and ``body`` only. ``origin`` / ``head`` / ``persona``
are fixed by the dispatch closure (:class:`RelayTurn`), so the session cannot name another turn
(``tests/test_relay_server.py::test_role_supplies_only_target_and_body``). Every send passes
:class:`~spirrow_mindwire.relay.core.RelaySendGuard` (control lines, marker, three per turn) and
fail-closed redaction of the body before it reaches the transport.

Errors: the role gets only :func:`~spirrow_mindwire.relay.core.role_error_text` — a fixed
sentence per known ``error_type``, ``RelayFailed`` otherwise. The server's ``message`` and
``details`` are logged after redaction and never returned
(``tests/test_relay_server.py::test_server_details_never_reach_the_role``).

Intended reader of a relay post (OBL-CHATROOM-PRODUCER-READER-SURFACE): the participants of the
target thread. Fallback surface when the target is resolved: (3) fail loudly to the posting role —
the server refuses it, the role is told with a fixed sentence and reports it in its own thread
(its own turn's reply is the durable surface). No successor thread is opened.

The transport (``chatroom_relay_post`` on the OAuth instance with the relay Bearer token) is
injected as :data:`RelayPost`; this module reads no credential.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server, tool

from ...magickit.readonly_redact import RedactionError, redact_result
from ...relay.core import RelaySendGuard, role_error_text

_log = logging.getLogger(__name__)

RELAY_SERVER_NAME = "mindwire-relay"
RELAY_TOOL = "relay_report"
RELAY_TOOL_NAMES: frozenset[str] = frozenset({RELAY_TOOL})
RELAY_ALLOWED_TOOLS: tuple[str, ...] = (f"mcp__{RELAY_SERVER_NAME}__{RELAY_TOOL}",)

REDACTION_REFUSED_TEXT = "relay refused: the body could not be redacted safely."


class RelayCallError(Exception):
    """Raised by a :data:`RelayPost` transport. Only ``error_type`` may reach the role."""

    def __init__(self, error_type: str | None, message: str = "", details: Any = None) -> None:
        super().__init__(message)
        self.error_type = error_type
        self.message = message
        self.details = details


@dataclass(frozen=True)
class RelayTurn:
    """The dispatch closure's fixed side of a relay: never supplied by the role."""

    origin_project: str
    origin_thread: str
    head_msg_id: str
    persona: str


RelayPost = Callable[[RelayTurn, str, str], Awaitable[dict[str, Any]]]
"""``post(turn, target, body)`` → the server's success payload, or raise :class:`RelayCallError`."""


def _text(text: str, *, error: bool) -> dict[str, Any]:
    out: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if error:
        out["is_error"] = True
    return out


def _log_failure(exc: Exception) -> None:
    raw = {
        "error_type": getattr(exc, "error_type", type(exc).__name__),
        "message": getattr(exc, "message", ""),
        "details": getattr(exc, "details", None),
    }
    try:
        _log.warning("relay.failed %s", json.dumps(redact_result(raw), ensure_ascii=False))
    except RedactionError:
        _log.warning("relay.failed (detail withheld: redaction failed)")


@dataclass
class RelayTool:
    turn: RelayTurn
    post: RelayPost
    guard: RelaySendGuard = field(default_factory=RelaySendGuard)

    async def call(self, args: dict[str, Any]) -> dict[str, Any]:
        target = args.get("target")
        body = args.get("body")
        if not isinstance(target, str) or not isinstance(body, str) or not target or not body:
            return _text(role_error_text("RelayIdentifierNotRepresentable"), error=True)
        try:
            safe_body = redact_result(body)
        except RedactionError:
            return _text(REDACTION_REFUSED_TEXT, error=True)
        refusal = self.guard.check(safe_body)
        if refusal is not None:
            return _text(refusal, error=True)
        try:
            result = await self.post(self.turn, target, safe_body)
        except RelayCallError as exc:
            _log_failure(exc)
            return _text(role_error_text(exc.error_type), error=True)
        except Exception as exc:  # any transport fault is RelayFailed, never its text
            _log_failure(exc)
            return _text(role_error_text(None), error=True)
        msg_id = result.get("msg_id") if isinstance(result, dict) else None
        return _text(f"relayed to {target}" + (f" as {msg_id}" if msg_id else ""), error=False)


def build_relay_tools(relay: RelayTool) -> list[SdkMcpTool[Any]]:
    @tool(
        RELAY_TOOL,
        "Post a report into a thread that your current thread references (same or other project, "
        "`<project>/<thread-id>` or `<thread-id>`). Report only: it cannot hand off, decide or "
        "close, control lines are refused, and at most three per turn.",
        {"target": str, "body": str},
    )
    async def relay_report(args: dict[str, Any]) -> dict[str, Any]:
        return await relay.call(args)

    return [relay_report]


def build_relay_mcp_server(
    *, enabled: bool, personas: tuple[str, ...], turn: RelayTurn, post: RelayPost
) -> McpSdkServerConfig | None:
    """The server config, or ``None`` when the flag is off or the persona is not admitted."""
    if not enabled or turn.persona not in personas:
        return None
    return create_sdk_mcp_server(
        name=RELAY_SERVER_NAME, version="0.1.0", tools=build_relay_tools(RelayTool(turn, post))
    )


__all__ = [
    "RELAY_ALLOWED_TOOLS",
    "RELAY_SERVER_NAME",
    "RELAY_TOOL",
    "RELAY_TOOL_NAMES",
    "RelayCallError",
    "RelayPost",
    "RelayTool",
    "RelayTurn",
    "build_relay_mcp_server",
    "build_relay_tools",
]
