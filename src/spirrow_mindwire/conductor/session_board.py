"""Duplicate-dispatch detection on Conclair's agent-session board (design v8, PR-B part 1).

T-duplicate-dispatch-onto-one-thread-has-no-detector. Before the conductor spawns an implementer
session for one identity on one thread, it declares that session on the T45 board and reads the
board back. Two lanes that both declare before they compare cannot both miss each other: the one
whose declaration committed second reads the first one's row (design v2 §2, msg-10344 Obj-8-2).

That holds under one assumption about ``session_list``: an answer is the board state after a
PREFIX of the single commit order of writes — it may lag, but never shows a later write while
hiding an earlier one. A lagging answer that misses our own row is ``STALE_READ``; one that holds
our row also holds every start committed before it. Pinned by
``tests/test_conductor_session_board_concurrency.py::test_every_interleaving_prefix_lagging_reads_at_most_one_clears``
(two concurrent claims, every interleaving, every lag 0-3: at most one ``CLEAR``, refused claims
end only their own rows); ``::test_non_prefix_read_breaks_the_guarantee`` shows the assumption is
load-bearing.

Open operational dependency: this repository does not establish that the production
``session_list`` (magickit #133 over Conclair ``agent_sessions``) gives prefix-consistent reads.
The tests above prove the algorithm under the assumption, not the service. If the service is
found to violate it, the guarantee in the first paragraph does not hold in production.

The order, per participating session (v6 msg-10353 §1, v7 msg-10356 §1):

1. pick the Claude Code session uuid (the adapter starts the CLI on it, PR-A ``SpawnContext``);
2. ``session_declare`` ``kind=start`` and require ``status=declared`` (the commit happened);
3. ``session_list`` for the project and identity;
4. our own row missing from the list ⇒ ``stale_read``; another un-ended row with the same
   ``thread_id`` ⇒ ``duplicate``; either way do not spawn;
5. otherwise spawn.

End is declared in two cases only (v4 msg-10348, v8 msg-10358 §2-2):

- before spawn, when the claim did not clear (no process exists yet): ``duplicate_detected``;
- after the run, when the adapter reported ``exit_confirmed is True``: ``run_ended``.

Every other outcome leaves the row open and logs the uuid for a person to check. That errs
toward a later lane stopping, never toward two lanes working.

This module talks only to magickit's MCP tools — no direct HTTP to Conclair (msg-10361 §1).
"""

from __future__ import annotations

import enum
import logging
import secrets
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..magickit.client import McpToolCaller

logger = logging.getLogger(__name__)

TOOL_DECLARE = "session_declare"
TOOL_LIST = "session_list"

#: ``source`` of every row this module writes: the conductor is the ``loop`` lane.
SOURCE_LOOP = "loop"

END_REASON_DUPLICATE = "duplicate_detected"
END_REASON_RUN_ENDED = "run_ended"

#: ``session_declare`` answers ``outcome_unknown`` when it cannot tell whether its write landed,
#: and says "resend to find out". A start with the same uuid is idempotent on the board (T45
#: rule 5, msg-10346 §0), so a start is sent at most this many times in all.
START_ATTEMPTS = 2


class ClaimVerdict(enum.Enum):
    """What the board said about one session before spawn."""

    #: Our row is on the board and nobody else holds the same thread and identity: spawn.
    CLEAR = "clear"
    #: Another un-ended row holds the same project, thread_id and identity: do not spawn.
    DUPLICATE = "duplicate"
    #: The list did not contain the row we had just committed: the read is behind, do not spawn.
    STALE_READ = "stale_read"
    #: The start was not confirmed as committed: do not spawn, and leave the row (if any) open.
    UNDECLARED = "undeclared"
    #: The start committed but the list could not be read: do not spawn.
    UNREADABLE = "unreadable"


@dataclass(frozen=True)
class SessionClaim:
    """One declared session (or the attempt to declare one).

    ``mindwire_session_id`` is the private token the board requires to accept the matching end
    write. It is never logged and never shown in ``repr`` (pinned by
    tests/test_conductor_session_board.py::test_private_token_never_logged_nor_in_repr and
    ::test_token_not_logged_on_echoing_exception).
    """

    verdict: ClaimVerdict
    cc_session_uuid: str
    thread_id: str
    identity: str
    mindwire_session_id: str = field(repr=False)
    #: ``cc_session_uuid`` of the other un-ended rows, for :attr:`ClaimVerdict.DUPLICATE`.
    holders: tuple[str, ...] = ()
    detail: str = ""

    @property
    def may_spawn(self) -> bool:
        return self.verdict is ClaimVerdict.CLEAR

    @property
    def start_committed(self) -> bool:
        """Whether the board confirmed our start row (every verdict but UNDECLARED)."""
        return self.verdict is not ClaimVerdict.UNDECLARED


def _status(payload: Any) -> str | None:
    if isinstance(payload, Mapping):
        value = payload.get("status")
        if isinstance(value, str):
            return value
    return None


class SessionBoard:
    """Declares and compares implementer sessions for one project (design v8)."""

    def __init__(
        self,
        mcp: McpToolCaller,
        *,
        project: str,
        uuid_factory: Callable[[], str] | None = None,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        if not project.strip():
            raise ValueError("SessionBoard requires a non-blank project")
        self._mcp = mcp
        self._project = project
        self._uuid_factory = uuid_factory or (lambda: str(uuid.uuid4()))
        self._token_factory = token_factory or (lambda: secrets.token_hex(16))

    @property
    def project(self) -> str:
        return self._project

    async def claim(self, thread_id: str, identity: str) -> SessionClaim:
        """Declare a new session for ``identity`` on ``thread_id`` and compare the board.

        Never raises for a board fault: every fault is a verdict that forbids the spawn.
        A claim that committed but did not clear is ended here (``duplicate_detected``),
        because nothing was spawned under it.
        """
        cc_uuid = self._uuid_factory()
        token = self._token_factory()

        def made(verdict: ClaimVerdict, **kw: Any) -> SessionClaim:
            return SessionClaim(
                verdict=verdict,
                cc_session_uuid=cc_uuid,
                thread_id=thread_id,
                identity=identity,
                mindwire_session_id=token,
                **kw,
            )

        start_args: dict[str, Any] = {
            "kind": "start",
            "cc_session_uuid": cc_uuid,
            "project": self._project,
            "source": SOURCE_LOOP,
            "mindwire_session_id": token,
            "identity": identity,
            "thread_id": thread_id,
        }
        status: str | None = None
        for _attempt in range(START_ATTEMPTS):
            status = await self._call_status(TOOL_DECLARE, start_args)
            if status != "outcome_unknown":
                break
        if status != "declared":
            claim = made(ClaimVerdict.UNDECLARED, detail=f"start status={status}")
            self._log_claim(claim)
            return claim

        try:
            payload = await self._mcp.call_tool(
                TOOL_LIST, {"project": self._project, "identity": identity}
            )
        except Exception as exc:
            payload = None
            # Type only, never the message: see _call_status.
            list_detail = f"list raised {type(exc).__name__}"
        else:
            list_detail = f"list status={_status(payload)}"
        items = self._items(payload)
        if items is None:
            claim = made(ClaimVerdict.UNREADABLE, detail=list_detail)
        else:
            claim = self._compare(items, made)
        self._log_claim(claim)
        if not claim.may_spawn:
            await self.end(claim, END_REASON_DUPLICATE)
        return claim

    async def end(self, claim: SessionClaim, end_reason: str) -> bool:
        """Declare the end of ``claim``'s row. ``True`` only on ``status=declared``.

        Any other answer leaves the row open; the uuid is logged so a person can check it.
        """
        status = await self._call_status(
            TOOL_DECLARE,
            {
                "kind": "end",
                "cc_session_uuid": claim.cc_session_uuid,
                "project": self._project,
                "source": SOURCE_LOOP,
                "mindwire_session_id": claim.mindwire_session_id,
                "identity": claim.identity,
                "thread_id": claim.thread_id,
                "end_reason": end_reason,
            },
        )
        if status == "declared":
            logger.info(
                "session_board.end uuid=%s thread=%s identity=%s reason=%s",
                claim.cc_session_uuid,
                claim.thread_id,
                claim.identity,
                end_reason,
            )
            return True
        logger.warning(
            "session_board.end_unconfirmed uuid=%s thread=%s identity=%s reason=%s status=%s "
            "— row left open, needs a person to check",
            claim.cc_session_uuid,
            claim.thread_id,
            claim.identity,
            end_reason,
            status,
        )
        return False

    async def _call_status(self, tool: str, args: dict[str, Any]) -> str | None:
        try:
            return _status(await self._mcp.call_tool(tool, args))
        except Exception as exc:
            # The exception TYPE only. Its message is not ours: a caller that echoes the request
            # arguments into it would carry ``mindwire_session_id`` into the log. Pinned by
            # tests/test_conductor_session_board.py::test_token_not_logged_on_echoing_exception
            logger.warning("session_board.%s failed (%s)", tool, type(exc).__name__)
            return None

    @staticmethod
    def _items(payload: Any) -> list[Mapping[str, Any]] | None:
        """The ``items`` of a ``listed`` answer, or ``None`` when the answer is not usable."""
        if _status(payload) != "listed":
            return None
        items = payload.get("items")
        if not isinstance(items, list) or not all(isinstance(i, Mapping) for i in items):
            return None
        return items

    @staticmethod
    def _compare(items: list[Mapping[str, Any]], made: Callable[..., SessionClaim]) -> SessionClaim:
        probe = made(ClaimVerdict.CLEAR)
        if not any(i.get("cc_session_uuid") == probe.cc_session_uuid for i in items):
            return made(ClaimVerdict.STALE_READ, detail="own row not in the list")
        holders = tuple(
            str(i.get("cc_session_uuid"))
            for i in items
            if i.get("thread_id") == probe.thread_id
            and i.get("ended_at") is None
            and i.get("cc_session_uuid") != probe.cc_session_uuid
        )
        if holders:
            return made(ClaimVerdict.DUPLICATE, holders=holders)
        return probe

    def _log_claim(self, claim: SessionClaim) -> None:
        log = logger.info if claim.may_spawn else logger.warning
        log(
            "session_board.claim verdict=%s uuid=%s project=%s thread=%s identity=%s "
            "holders=%s detail=%s",
            claim.verdict.value,
            claim.cc_session_uuid,
            self._project,
            claim.thread_id,
            claim.identity,
            ",".join(claim.holders) or "-",
            claim.detail or "-",
        )


__all__ = [
    "END_REASON_DUPLICATE",
    "END_REASON_RUN_ENDED",
    "SOURCE_LOOP",
    "START_ATTEMPTS",
    "TOOL_DECLARE",
    "TOOL_LIST",
    "ClaimVerdict",
    "SessionBoard",
    "SessionClaim",
]
