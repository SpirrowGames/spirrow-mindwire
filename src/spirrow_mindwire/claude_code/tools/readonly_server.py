"""In-process MCP server ``mindwire-readonly``: read-only Magickit tools for Bohr and Heisenberg.

Decision record: ``docs/adr/ADR-2026-12-06-26-role-readonly-magickit-tools.md``. Bohr (proposer)
and Heisenberg (implementer) get these so they can read a missing message, a related or
other-project thread, an identity record, a task or the deploy / service state themselves,
instead of asking a person to paste it or raising a HUMAN-TASK. Einstein (naysayer) does not get
this server; its options are unchanged.

Shape — the same as ``mindwire-ledger`` (:mod:`.ledger_server`), for the same reasons:

* It is in-process (``type: "sdk"``). No external http / stdio server, no claude.ai connector, and
  no credential or URL in the role's context: each call is forwarded through the daemon's own
  Magickit client (the one ``LedgerNotes`` uses). ``connect()`` returning still means every tool
  is available, so T43's ``spawn.ready`` rule holds (``tests/test_role_tool_surface.py``).
* The server lists exactly :data:`READONLY_TOOL_NAMES`. Each was chosen by reading its
  implementation on Magickit ``origin/main``, not by its name (rationale per tool in
  :data:`READONLY_TOOL_SPECS`). Attaching the real Magickit server instead would expose all of its
  tools, including the write and session-starting ones.
* Only the arguments a tool declares are forwarded; anything else in the call is dropped.

Every result passes :func:`~spirrow_mindwire.magickit.readonly_redact.redact_result` before it
reaches the session. If the Magickit call fails, or the result cannot be redacted, the session
gets a fixed error string and never the raw payload or the exception text (which can carry the
Magickit URL). The daemon log names the tool and the exception class only (C-42 / C-8').

Each call emits one observational ``readonly_tool.call`` event (role, tool, outcome; never
arguments or payload) through the session's ``on_event_log`` — the same channel the ledger tools
use. A raising sink is isolated (I7).
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from claude_agent_sdk import McpSdkServerConfig, SdkMcpTool, create_sdk_mcp_server, tool

from ...dispatcher.event_log import EVENT_FIELD_AUTHOR
from ...magickit.client import McpToolCaller
from ...magickit.readonly_redact import RedactionError, redact_result
from ...ulid_util import new_ulid
from ...value_objects import Event, Role

logger = logging.getLogger(__name__)

READONLY_SERVER_NAME = "mindwire-readonly"

EVENT_KIND_READONLY_TOOL_CALL = "readonly_tool.call"

_STR: dict[str, Any] = {"type": "string"}
_INT: dict[str, Any] = {"type": "integer"}
_BOOL: dict[str, Any] = {"type": "boolean"}


def _schema(required: tuple[str, ...] = (), **props: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "properties": dict(props), "required": list(required)}


@dataclass(frozen=True)
class ReadonlyToolSpec:
    """One proxied tool: the Magickit tool of the same name, its arguments, and why it is here."""

    name: str
    description: str
    input_schema: dict[str, Any]
    rationale: str
    """Why this tool is read-only, from its implementation on Magickit ``origin/main``."""


READONLY_TOOL_SPECS: tuple[ReadonlyToolSpec, ...] = (
    ReadonlyToolSpec(
        "chatroom_get_thread",
        "Read one chatroom thread and its messages (any project). Read-only. "
        "Infrastructure values in the result appear as placeholders.",
        _schema(
            ("project", "thread_id"),
            project=_STR,
            thread_id=_STR,
            mode={"type": "string", "enum": ["full", "summary"]},
            digest={"type": "string", "enum": ["off", "include", "only"]},
        ),
        "one Conclair GET /threads/{id}; `digest` reads the stored digest, never makes one",
    ),
    ReadonlyToolSpec(
        "chatroom_list_threads",
        "List the threads of a project, newest activity first, with optional status / owner "
        "filters. Read-only.",
        _schema(
            ("project",),
            project=_STR,
            status_filter={"type": "array", "items": _STR},
            owner=_STR,
            limit=_INT,
            offset=_INT,
        ),
        "one Conclair GET /threads; no read marker is set",
    ),
    ReadonlyToolSpec(
        "chatroom_list_events",
        "List chatroom audit events (open / post / status transition / mark read) of a project, "
        "optionally for one thread and a time window. Read-only.",
        _schema(
            ("project",),
            project=_STR,
            thread_id=_STR,
            action={
                "type": "string",
                "enum": ["", "open_thread", "post_message", "status_transition", "mark_read"],
            },
            since=_STR,
            until=_STR,
            limit=_INT,
            offset=_INT,
        ),
        "one Conclair GET /events",
    ),
    ReadonlyToolSpec(
        "get_identity",
        "Read one cross-project identity record (e.g. a persona name). Read-only.",
        _schema(("identity_name",), identity_name=_STR, user=_STR),
        "Prismind get_identity only; documented by Magickit as a read-only diagnostic",
    ),
    ReadonlyToolSpec(
        "get_task",
        "Read one Magickit task with its details. `phase` may be empty to resolve it from the "
        "task id. Read-only.",
        _schema(
            ("task_id", "phase"),
            task_id=_STR,
            phase=_STR,
            project=_STR,
            include_related_knowledge=_BOOL,
            include_linked_docs=_BOOL,
            user=_STR,
        ),
        "Prismind get_task plus knowledge searches for linked docs / related knowledge; no write",
    ),
    ReadonlyToolSpec(
        "list_tasks",
        "List a project's Magickit tasks with optional phase / status / priority filters. "
        "Read-only.",
        _schema(
            phase=_STR,
            status=_STR,
            priority=_STR,
            project=_STR,
            include_blocked=_BOOL,
            user=_STR,
        ),
        "Prismind get_progress plus in-process sorting; no write",
    ),
    ReadonlyToolSpec(
        "deploy_targets",
        "List the deploy targets Magickit knows. Read-only.",
        _schema(),
        "builds a list from the static in-source registry; touches nothing",
    ),
    ReadonlyToolSpec(
        "deploy_status",
        "Read one deploy request and, once it has run, its result (deployed_sha, "
        "service_state, steps). Read-only.",
        _schema(("request_id",), request_id=_STR),
        "loads one record from the deploy store; no write",
    ),
    ReadonlyToolSpec(
        "deploy_history",
        "Read the deploy audit trail, optionally for one target. Read-only.",
        _schema(limit=_INT, target=_STR),
        "reads the deploy audit log and request records; no write",
    ),
    ReadonlyToolSpec(
        "service_health",
        "Check the health of the platform services in one call. Read-only.",
        _schema(),
        "concurrent health GETs to the platform services and one log line; no state change",
    ),
    ReadonlyToolSpec(
        "host_task_targets",
        "List the logical service hosts, their targets and the probe catalogue (names only). "
        "Read-only.",
        _schema(),
        "returns the static in-source host registry (names only); touches nothing",
    ),
)

READONLY_TOOL_NAMES: frozenset[str] = frozenset(spec.name for spec in READONLY_TOOL_SPECS)
"""Every tool the server exposes. ``tests/test_role_tool_surface.py`` pins equality."""

READONLY_ALLOWED_TOOLS: tuple[str, ...] = tuple(
    f"mcp__{READONLY_SERVER_NAME}__{name}" for name in sorted(READONLY_TOOL_NAMES)
)
"""The SDK-qualified names, for ``allowed_tools`` and the proposer's ``can_use_tool`` guard."""

# Fixed strings: the session never sees exception text, which can carry the Magickit URL.
CALL_FAILED_TEXT = (
    "readonly tool error: the Magickit call failed (transport failure or an error answer). "
    "Details are kept out of this session; retry once, then report the tool name in the thread."
)
WITHHELD_TEXT = (
    "readonly tool error: the result could not be checked for infrastructure values, so it was "
    "withheld (fail-closed). Report the tool name in the thread."
)

OUTCOME_OK = "ok"
OUTCOME_CALL_FAILED = "call_failed"
OUTCOME_WITHHELD = "withheld"


@dataclass(frozen=True)
class ReadonlyProxy:
    """Forwards one allowlisted tool call to Magickit and redacts what comes back."""

    mcp: McpToolCaller
    role: Role
    on_event: Callable[[Event], Awaitable[None]]

    async def call(self, spec: ReadonlyToolSpec, args: dict[str, Any]) -> dict[str, Any]:
        declared = spec.input_schema["properties"]
        forwarded = {key: value for key, value in args.items() if key in declared}
        try:
            raw = await self.mcp.call_tool(spec.name, forwarded)
        except Exception as exc:
            # Class name only: the message of a transport error names the Magickit endpoint.
            logger.warning("readonly tool %s failed: %s", spec.name, type(exc).__name__)
            await self._emit(spec.name, OUTCOME_CALL_FAILED)
            return _error(CALL_FAILED_TEXT)
        try:
            text = json.dumps(redact_result(raw), ensure_ascii=False)
        except (RedactionError, TypeError, ValueError) as exc:
            logger.warning("readonly tool %s result withheld: %s", spec.name, type(exc).__name__)
            await self._emit(spec.name, OUTCOME_WITHHELD)
            return _error(WITHHELD_TEXT)
        await self._emit(spec.name, OUTCOME_OK)
        return {"content": [{"type": "text", "text": text}]}

    async def _emit(self, tool_name: str, outcome: str) -> None:
        event = Event(
            event_id=new_ulid(),
            occurred_at=datetime.now(UTC),
            kind=EVENT_KIND_READONLY_TOOL_CALL,
            fields={
                EVENT_FIELD_AUTHOR: self.role.value,
                "role": self.role.value,
                "tool": tool_name,
                "outcome": outcome,
            },
        )
        try:
            await self.on_event(event)
        except Exception:
            logger.warning("on_event_log raised for %s; isolated per I7", event.kind)


def _error(text: str) -> dict[str, Any]:
    # ``is_error``, not ``isError``: the SDK's in-process server reads ``result.get("is_error")``
    # when it builds the ``CallToolResult`` (claude_agent_sdk ``create_sdk_mcp_server``), and
    # silently drops any other spelling. Pinned by ``tests/test_readonly_server.py``.
    return {"content": [{"type": "text", "text": text}], "is_error": True}


def build_readonly_tools(proxy: ReadonlyProxy) -> list[SdkMcpTool[Any]]:
    """One SDK tool per :data:`READONLY_TOOL_SPECS` entry, each bound to ``proxy``."""

    def bind(spec: ReadonlyToolSpec) -> SdkMcpTool[Any]:
        async def handler(args: dict[str, Any]) -> dict[str, Any]:
            return await proxy.call(spec, args)

        return tool(spec.name, spec.description, spec.input_schema)(handler)

    return [bind(spec) for spec in READONLY_TOOL_SPECS]


def build_readonly_mcp_server(
    mcp: McpToolCaller,
    *,
    role: Role,
    on_event: Callable[[Event], Awaitable[None]],
) -> McpSdkServerConfig:
    """The in-process server config, for ``mcp_servers={READONLY_SERVER_NAME: ...}``.

    Refuses the naysayer: Einstein's surface stays exactly as it was (ADR-2026-12-06-26).
    """
    if role not in (Role.PROPOSER, Role.IMPLEMENTER):
        raise ValueError(f"{READONLY_SERVER_NAME} is for proposer / implementer only")
    proxy = ReadonlyProxy(mcp=mcp, role=role, on_event=on_event)
    return create_sdk_mcp_server(
        name=READONLY_SERVER_NAME, version="0.1.0", tools=build_readonly_tools(proxy)
    )


__all__ = [
    "CALL_FAILED_TEXT",
    "EVENT_KIND_READONLY_TOOL_CALL",
    "OUTCOME_CALL_FAILED",
    "OUTCOME_OK",
    "OUTCOME_WITHHELD",
    "READONLY_ALLOWED_TOOLS",
    "READONLY_SERVER_NAME",
    "READONLY_TOOL_NAMES",
    "READONLY_TOOL_SPECS",
    "WITHHELD_TEXT",
    "ReadonlyProxy",
    "ReadonlyToolSpec",
    "build_readonly_mcp_server",
    "build_readonly_tools",
]
