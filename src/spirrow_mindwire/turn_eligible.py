"""``mindwire turn-eligible``: is it ``persona``'s turn on a thread, as the conductor would judge?

T-conductor-passes-thread-to-session-tools (Bohr msg-12050 Obj-2-2, msg-12053 Obj-3-3, msg-12055
Obj-4-1). The manual lane's ``mindwire-turn`` skill picks the thread it works on before it calls
any session tool (``resume`` / ``checkpoint`` with ``thread=``). It must not pick a thread that is
not its turn -- one addressed to another persona, or one waiting on a ``BLOCKED-ON:`` condition --
and it must not interpret control lines itself, or it drifts from the conductor. So it asks this
command, which reads the thread and resolves its latest message with the same call the conductor
uses (:func:`~spirrow_mindwire.conductor.handoff.resolve_head_handoff`) and the same roster
(``settings.conductor.roster``).

Output: one JSON object on stdout, ``{"eligible": bool, "reason": str, "last_msg_id": str|null}``.
Exit 0 whether ``eligible`` is true or false -- the skill reads ``eligible``, never the exit code,
as permission to proceed. A read that fails (transport, refused, malformed answer) is exit 1 with a
one-line summary on stderr and nothing on stdout.

Reasons, in the order they are checked:

* ``not_a_loop_persona`` -- ``persona`` is not a roster identity (exact spelling) holding
  proposer / implementer / naysayer. Checked before any read, so the answer does not depend on
  the thread (``tests/test_turn_eligible_cli.py::test_persona_guard_*``).
* ``thread_not_found`` -- the chatroom answers ``ChatroomNotFoundError``.
* ``thread_other_project`` -- the thread the chatroom returned names another project.
  (An answer whose ``thread.thread_id`` is not the requested id, whose ``messages`` is not a
  list, or whose last message is not an object with a string ``msg_id`` is a failed read --
  exit 1, no verdict.)
* ``thread_closed`` -- the thread's status is finished (:data:`~spirrow_mindwire.chatroom.status.
  FINISHED_STATUSES`).
* ``thread_empty`` -- the thread has no message.
* ``handoff:<kind>[:<malformed>]`` -- the resolved head. Eligible only when ``kind`` is ``role``
  and the resolved identity is ``persona``; ``handoff:role`` naming someone else is
  ``handoff:role:other``.

This module posts nothing to any chatroom thread, so it has no resolved-thread fallback surface to
declare (OBL-CHATROOM-PRODUCER-READER-SURFACE does not apply). It calls only
``chatroom_get_thread``, through :class:`~spirrow_mindwire.magickit.read_only.ReadOnlyMcp`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Protocol

from .chatroom.status import is_terminal_status
from .conductor.handoff import HandoffKind, resolve_head_handoff
from .magickit.client import MagickitMcpError
from .value_objects import Role

READ_TOOLS: frozenset[str] = frozenset({"chatroom_get_thread"})

#: The roles the manual lane runs a turn for. A roster identity holding anything else (or a name
#: the roster does not hold, Fermi included -- D2 stays with the conductor) is never eligible.
LOOP_ROLES: frozenset[Role] = frozenset({Role.PROPOSER, Role.IMPLEMENTER, Role.NAYSAYER})

#: The chatroom's own classification of a missing thread (Conclair ``error_type``).
NOT_FOUND_ERROR_TYPE = "ChatroomNotFoundError"


class ToolCaller(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


@dataclass(frozen=True)
class Eligibility:
    eligible: bool
    reason: str
    last_msg_id: str | None = None

    def to_json(self) -> str:
        return json.dumps(
            {"eligible": self.eligible, "reason": self.reason, "last_msg_id": self.last_msg_id},
            ensure_ascii=True,
            sort_keys=True,
        )


class ThreadReadError(RuntimeError):
    """The thread could not be read; ``turn-eligible`` exits 1 and prints no verdict."""


def is_loop_persona(persona: str, roster: Mapping[str, Role]) -> bool:
    """``persona`` is a roster key, spelled exactly, whose role is a loop role."""
    return persona in roster and roster[persona] in LOOP_ROLES


def judge_head(
    persona: str,
    latest: Mapping[str, Any],
    roster: Mapping[str, Role],
) -> Eligibility:
    """Eligibility from the latest message alone (the thread checks are done by the caller)."""
    msg_id = latest.get("msg_id")
    last = str(msg_id) if msg_id is not None else None
    handoff = resolve_head_handoff(latest, roster)
    if handoff.kind is HandoffKind.ROLE:
        if handoff.identity == persona:
            return Eligibility(True, "handoff:role", last)
        return Eligibility(False, "handoff:role:other", last)
    reason = f"handoff:{handoff.kind.value}"
    if handoff.malformed is not None:
        reason += f":{handoff.malformed.value}"
    return Eligibility(False, reason, last)


async def judge(
    mcp: ToolCaller,
    *,
    project: str,
    thread_id: str,
    persona: str,
    roster: Mapping[str, Role],
) -> Eligibility:
    """Read ``thread_id`` and judge it for ``persona``. Raises :class:`ThreadReadError`."""
    if not is_loop_persona(persona, roster):
        return Eligibility(False, "not_a_loop_persona")
    try:
        result = await mcp.call_tool(
            "chatroom_get_thread",
            {"project": project, "thread_id": thread_id, "mode": "full"},
        )
    except MagickitMcpError as exc:
        if exc.error_type == NOT_FOUND_ERROR_TYPE:
            return Eligibility(False, "thread_not_found")
        raise ThreadReadError(f"chatroom_get_thread failed: {exc}") from exc
    if not isinstance(result, dict) or not isinstance(result.get("thread"), dict):
        raise ThreadReadError("chatroom_get_thread answered without a thread object")
    thread = result["thread"]
    # The verdict is bound to the thread that was asked for: an answer about another thread
    # (or one that does not say which thread it is) is malformed, never a verdict
    # (tests/test_turn_eligible_cli.py::test_answer_for_another_thread_is_a_failed_read).
    if thread.get("thread_id") != thread_id:
        raise ThreadReadError("chatroom_get_thread answered for another or an unnamed thread")
    # The head is the collection's real last element: nothing is filtered or normalised away,
    # so an unreadable head can never fall back to an older message
    # (tests/test_turn_eligible_cli.py::test_malformed_messages_are_a_failed_read).
    messages = result.get("messages")
    if not isinstance(messages, list):
        raise ThreadReadError("chatroom_get_thread answered without a messages list")
    last: dict[str, Any] | None = None
    if messages:
        head = messages[-1]
        if not (isinstance(head, dict) and isinstance(head.get("msg_id"), str)):
            raise ThreadReadError("chatroom_get_thread answered with an unreadable latest message")
        last = head
    last_id = last["msg_id"] if last is not None else None
    if thread.get("project") != project:
        return Eligibility(False, "thread_other_project", last_id)
    if is_terminal_status(str(thread.get("status", ""))):
        return Eligibility(False, "thread_closed", last_id)
    if last is None:
        return Eligibility(False, "thread_empty")
    return judge_head(persona, last, roster)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--project", required=True, help="chatroom project id")
    parser.add_argument("--thread", required=True, help="thread id")
    parser.add_argument("--persona", required=True, help="canonical persona name (e.g. Heisenberg)")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="mindwire.toml to read [conductor].roster from (default: the standard location)",
    )
    parser.add_argument("--url", default=None, help="magickit MCP URL (default: in-code/env)")


def run(args: argparse.Namespace, *, mcp: ToolCaller | None = None) -> int:
    """CLI body: print the verdict JSON and return 0, or report a failed read and return 1."""
    from .config import load_settings

    try:
        roster = dict(load_settings(args.config).conductor.roster)
        if mcp is None:
            from .magickit.client import StreamableHttpChatroomMcp
            from .magickit.read_only import ReadOnlyMcp

            mcp = ReadOnlyMcp(
                StreamableHttpChatroomMcp(args.url), READ_TOOLS, label="turn_eligible"
            )
        verdict = asyncio.run(
            judge(
                mcp,
                project=args.project,
                thread_id=args.thread,
                persona=args.persona,
                roster=roster,
            )
        )
    except Exception as exc:
        summary = " ".join(str(exc).split()) or "-"
        print(f"turn-eligible: cannot judge: {type(exc).__name__}: {summary}", file=sys.stderr)
        return 1
    print(verdict.to_json())
    return 0
