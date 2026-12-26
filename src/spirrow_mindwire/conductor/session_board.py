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

Closing a row whose conductor died (T-session-board-row-orphaned-by-host-crash-blocks-thread-
forever, design v3 msg-10818, go msg-10819):

- With a :class:`~.session_claim_store.ClaimStore` wired, the row's record — its private token
  included — is written BEFORE the start is sent; a record that cannot be written means no start
  and no spawn (``UNDECLARED``). Pinned by
  ``tests/test_session_board_claim_record.py::test_record_written_before_start`` and
  ``::test_unwritable_record_sends_no_start``. ``mindwire session-board-recover`` closes the row
  later from that record.
- An end has succeeded when the board answers ``declared``, or ``conflict`` with ``field=ended_at``
  and ``reason=already_set`` — and nothing else (:func:`classify_end`). The second answer means the
  row is ours (Conclair checks ``mindwire_session_id`` before anything else on a loop row) and is
  already ended, so a retried end after a crash still completes. ``outcome_unknown`` is resent
  once. Pinned by ``tests/test_session_board_claim_record.py::test_end_outcomes``.
- This relies on Conclair's ``agent_sessions`` contract: the token check comes first (rule 1), a
  loop row's ``ended_at`` is written once (rule 4) and a later start never clears it (rule 5), and
  an end with no row inserts an ended row. Conclair pins it in ``tests/unit/test_agent_session.py``
  ``::test_loop_row_end_is_not_withdrawn_by_start``, ``::test_ended_at_is_written_once`` and
  ``::test_insert_with_end_writes_end``; if that contract changes, revisit this module.
- A ``duplicate`` verdict classifies each holder against this host's records (``local_alive`` /
  ``local_dead`` / ``unknown``) and hands every holder that is not ``local_alive`` to the
  ``holder_sink`` (the loop prints it for the sweep's operator notification). Pinned by
  ``tests/test_session_board_claim_record.py::test_holder_classification``.

This module talks only to magickit's MCP tools — no direct HTTP to Conclair (msg-10361 §1).
"""

from __future__ import annotations

import enum
import logging
import os
import re
import secrets
import stat
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any
from urllib.parse import quote, unquote

from ..magickit.client import McpToolCaller
from .boot_id import BOOT_ID_UNKNOWN, read_boot_id
from .session_claim_store import (
    ClaimRecord,
    ClaimStore,
    ClaimStoreRefused,
    ProcessFacts,
    current_process_facts,
    process_matches,
    utc_now_iso,
)

logger = logging.getLogger(__name__)

TOOL_DECLARE = "session_declare"
TOOL_LIST = "session_list"

#: ``source`` of every row this module writes: the conductor is the ``loop`` lane.
SOURCE_LOOP = "loop"

END_REASON_DUPLICATE = "duplicate_detected"
END_REASON_RUN_ENDED = "run_ended"
#: ``mindwire session-board-recover`` / ``slot-recover`` closing a row whose turn is gone.
END_REASON_OPERATOR_RECOVERED = "operator_recovered"

#: How many times an end is sent in all when the board answers ``outcome_unknown``.
END_ATTEMPTS = 2

HOLDER_LOCAL_ALIVE = "local_alive"
HOLDER_LOCAL_DEAD = "local_dead"
HOLDER_UNKNOWN = "unknown"
#: The three holder classes above, the closed set every producer and reader of a holder uses.
HOLDER_CLASSES = frozenset({HOLDER_LOCAL_ALIVE, HOLDER_LOCAL_DEAD, HOLDER_UNKNOWN})
#: The identifier written for a holder whose own identifier cannot be carried safely.
HOLDER_UUID_INVALID = "?"
_HOLDER_UUID_RE = re.compile(r"[0-9A-Za-z-]{1,64}")


def normalize_holder(uuid: object, klass: object) -> tuple[str, str]:
    """One holder as ``(uuid, class)`` that is safe to carry in a ``<uuid>:<class>,...`` token.

    T-stall-ledger-shows-symptoms-not-roots (PR-gate #722 round 2). A holder is never dropped, so
    its class is never lost: an identifier that is not a uuid-like token (whitespace, ``:``, ``,``,
    anything else) becomes :data:`HOLDER_UUID_INVALID`, and a class outside
    :data:`HOLDER_CLASSES` becomes :data:`HOLDER_UNKNOWN`. The conductor applies it before writing
    the stop line and the head-skip CLI and stall ledger apply it again on reading. Pinned by
    tests/test_claim_refusal_reason.py::test_holder_survives_the_transport_boundary.
    """
    # ``fullmatch``, not ``match`` with ``$``: ``$`` accepts a final newline (gate round 3).
    ok = isinstance(uuid, str) and _HOLDER_UUID_RE.fullmatch(uuid) is not None
    uuid_s = uuid if ok and isinstance(uuid, str) else HOLDER_UUID_INVALID
    klass_s = klass if isinstance(klass, str) and klass in HOLDER_CLASSES else HOLDER_UNKNOWN
    return uuid_s, klass_s


#: Characters of a claim-line value (state root, host) written as-is; everything else (a space in
#: a Windows path, ``=``, ``%``) is percent-encoded so the line stays ``key=value`` separable.
_STATE_ROOT_SAFE = "/\\:._-~"

#: The claim line's format version. Only a ``v=2`` line carries ``host=`` / ``boot_id=`` /
#: ``state_root=``, and all of them come before the free-text ``detail=`` (gate round 1 Obj-2,
#: ruling msg-12153 item 2a), so no earlier line and no ``detail`` can supply them.
CLAIM_LINE_VERSION = "2"


def encode_state_root(state_root: str | None) -> str:
    """A claim-line value (the state root, the host): percent-encoded, ``-`` when there is none.

    Never raises: a value that cannot be encoded (a POSIX path holding a ``surrogateescape``
    byte) is ``-``, the missing-value sentinel, so logging can never abort a claim (gate round 1
    Obj-7, ruling msg-12153 item 7). :func:`decode_state_root` inverts it. Pinned by
    ``tests/test_session_board_claim_log_fields.py::test_state_root_round_trips`` and
    ``::test_unencodable_state_root_is_logged_missing_and_claim_unaffected``.
    """
    if state_root is None or not state_root.strip():
        return "-"
    try:
        return quote(state_root, safe=_STATE_ROOT_SAFE)
    except Exception:
        return "-"


def decode_state_root(value: str) -> str | None:
    """Inverse of :func:`encode_state_root`; ``None`` for ``-``."""
    if value == "-" or not value:
        return None
    return unquote(value)


def resolve_existing_dir(path: str | os.PathLike[str] | None) -> str | None:
    """``path`` as a resolved directory that counts as evidence, or ``None``.

    The rule: the kernel's walk of the original spelling is the evidence. The resolved string is
    accepted only when the kernel agrees it names the same directory: ``os.stat(path)`` must
    succeed and be a directory, ``os.path.realpath(path, strict=True)`` must succeed, and
    ``os.stat`` of the result must be that same directory (``os.path.samestat``). Any exception
    or failed check gives ``None``; there is no lexical or non-strict fallback. The claim side
    (``state_root=`` on the claim line) and the recovery dry-run (``no_lease``) both use this one
    helper, so they cannot drift apart. History: gate rounds 2-4 of #696 were each one spelling
    where string resolution and the kernel disagreed (symlink, missing component, file before
    ``..``; rulings msg-12178 / msg-12192 / msg-12217)."""
    if path is None:
        return None
    try:
        spelled = os.fspath(path)
        if not spelled.strip():
            return None
        walked = os.stat(spelled)
        if not stat.S_ISDIR(walked.st_mode):
            return None
        resolved = os.path.realpath(spelled, strict=True)
        named = os.stat(resolved)
        if not stat.S_ISDIR(named.st_mode) or not os.path.samestat(walked, named):
            return None
        return resolved
    except Exception:
        return None


class EndOutcome(enum.Enum):
    """What the board said to one end declaration."""

    #: ``declared``: this end ended the row.
    ENDED = "ended"
    #: ``conflict field=ended_at reason=already_set``: the token matched and the row had already
    #: ended (an earlier end of ours landed).
    ALREADY_ENDED = "already_ended"
    #: Anything else: the row may still be open.
    FAILED = "failed"

    @property
    def row_ended(self) -> bool:
        return self is not EndOutcome.FAILED


def classify_end(payload: Any) -> EndOutcome:
    """The strict reading of an end answer (v3 Obj-2-2): no other ``conflict`` is a success."""
    status = _status(payload)
    if status == "declared":
        return EndOutcome.ENDED
    if (
        status == "conflict"
        and isinstance(payload, Mapping)
        and payload.get("field") == "ended_at"
        and payload.get("reason") == "already_set"
    ):
        return EndOutcome.ALREADY_ENDED
    return EndOutcome.FAILED


async def declare_end(
    mcp: McpToolCaller,
    *,
    project: str,
    cc_session_uuid: str,
    mindwire_session_id: str,
    identity: str,
    thread_id: str,
    end_reason: str,
) -> tuple[EndOutcome, str]:
    """Send one end (twice when the first answer is ``outcome_unknown``). Never raises.

    Returns the outcome and a short detail naming the last status (never the token).
    """
    args = {
        "kind": "end",
        "cc_session_uuid": cc_session_uuid,
        "project": project,
        "source": SOURCE_LOOP,
        "mindwire_session_id": mindwire_session_id,
        "identity": identity,
        "thread_id": thread_id,
        "end_reason": end_reason,
    }
    detail = "-"
    for _attempt in range(END_ATTEMPTS):
        try:
            payload = await mcp.call_tool(TOOL_DECLARE, args)
        except Exception as exc:
            # The exception TYPE only (see SessionBoard._call_status).
            logger.warning("session_board.%s failed (%s)", TOOL_DECLARE, type(exc).__name__)
            return EndOutcome.FAILED, f"raised {type(exc).__name__}"
        status = _status(payload)
        detail = f"status={status}"
        if status == "conflict" and isinstance(payload, Mapping):
            detail += f" field={payload.get('field')} reason={payload.get('reason')}"
        if status != "outcome_unknown":
            return classify_end(payload), detail
    return EndOutcome.FAILED, detail


@dataclass(frozen=True)
class HolderNotice:
    """A duplicate holder that a person should look at (D-4). Carries no token."""

    holder: str
    classification: str
    project: str
    thread_id: str
    identity: str
    claimant: str
    hostname: str | None = None
    turn_id: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "holder": self.holder,
            "class": self.classification,
            "project": self.project,
            "thread": self.thread_id,
            "identity": self.identity,
            "claimant": self.claimant,
            "hostname": self.hostname,
            "turn_id": self.turn_id,
        }


#: Why a claimed row was left open at the end of a run (T-session-board-rows-leak-without-host-
#: crash D-2). ``exit_unconfirmed``: the session was halted but the adapter did not report
#: ``exit_confirmed is True``. ``end_unconfirmed``: the end was sent but the board did not confirm
#: it. ``spawn_unconfirmed``: the spawn raised with no handle and no proof that no process started
#: (a timeout, any other error, or a pre-start refusal after an earlier attempt timed out), so a
#: process may exist under the row (PR #691 gate round 2 Obj-2-3: this cause was ``not_spawned``,
#: which asserted an absence the conductor cannot establish). ``cleanup_incomplete``: the end
#: attempt itself timed out, raised or was cancelled before it reached this claim.
ROW_OPEN_EXIT_UNCONFIRMED = "exit_unconfirmed"
ROW_OPEN_END_UNCONFIRMED = "end_unconfirmed"
ROW_OPEN_SPAWN_UNCONFIRMED = "spawn_unconfirmed"
ROW_OPEN_CLEANUP_INCOMPLETE = "cleanup_incomplete"


@dataclass(frozen=True)
class RowOpenNotice:
    """A claimed row this run could not end, for a person to check (D-2). Carries no token."""

    cc_session_uuid: str
    project: str
    thread_id: str
    identity: str
    cause: str
    exit_confirmed: bool | None

    def to_json(self) -> dict[str, Any]:
        return {
            "uuid": self.cc_session_uuid,
            "project": self.project,
            "thread": self.thread_id,
            "identity": self.identity,
            "cause": self.cause,
            "exit_confirmed": self.exit_confirmed,
        }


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
    #: One of ``local_alive`` / ``local_dead`` / ``unknown`` per holder, same order.
    holder_classes: tuple[str, ...] = ()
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


async def list_board_rows(
    mcp: McpToolCaller, project: str, identity: str | None = None
) -> tuple[list[Mapping[str, Any]] | None, str]:
    """One ``session_list`` read of ``project`` (optionally one ``identity``). Never raises.

    Returns the rows, or ``None`` when the answer is not usable, with a short detail that never
    carries the exception's message (a caller echoing the request would leak nothing today, but
    the rule is the same as :meth:`SessionBoard._call_status`). The one reader of the board shared
    by :meth:`SessionBoard.claim` and ``mindwire session-board-audit``
    (T-session-board-rows-leak-without-host-crash v2 Obj-1-4). One call, no paging: the claim has
    always read the board in one answer.
    """
    args: dict[str, Any] = {"project": project}
    if identity is not None:
        args["identity"] = identity
    try:
        payload = await mcp.call_tool(TOOL_LIST, args)
    except Exception as exc:
        return None, f"list raised {type(exc).__name__}"
    return SessionBoard._items(payload), f"list status={_status(payload)}"


def classify_holder_record(
    record: ClaimRecord | None,
    *,
    here: str,
    alive: Callable[[int, float | None], bool],
) -> str:
    """``local_alive`` / ``local_dead`` / ``unknown`` for a row, from this host's claim record."""
    if record is None or record.hostname != here or record.conductor_pid is None:
        return HOLDER_UNKNOWN
    if alive(record.conductor_pid, record.conductor_create_time):
        return HOLDER_LOCAL_ALIVE
    return HOLDER_LOCAL_DEAD


class SessionBoard:
    """Declares and compares implementer sessions for one project (design v8)."""

    def __init__(
        self,
        mcp: McpToolCaller,
        *,
        project: str,
        uuid_factory: Callable[[], str] | None = None,
        token_factory: Callable[[], str] | None = None,
        claim_store: ClaimStore | None = None,
        process_facts: Callable[[], ProcessFacts] | None = None,
        turn_id: str | None = None,
        repo_dir: str | None = None,
        holder_sink: Callable[[HolderNotice], None] | None = None,
        row_open_sink: Callable[[RowOpenNotice], None] | None = None,
        process_alive: Callable[[int, float | None], bool] | None = None,
        state_root: str | None = None,
        boot_id: Callable[[], str] | None = None,
    ) -> None:
        """``claim_store`` ``None`` keeps the token in memory only (a host without turn
        isolation, v2 Obj-1-1); every holder then classifies as ``unknown``.

        ``state_root`` (the conductor's state dir, where its slot leases live) and ``boot_id``
        (default :func:`~.boot_id.read_boot_id`) go on every claim log line, so a later
        ``session-board-recover`` can tie a row to the run's own lease store and boot
        (T-session-board-recover-without-claim-store v3 Obj-2-1 / Obj-2-2)."""
        if not project.strip():
            raise ValueError("SessionBoard requires a non-blank project")
        self._mcp = mcp
        self._project = project
        self._uuid_factory = uuid_factory or (lambda: str(uuid.uuid4()))
        self._token_factory = token_factory or (lambda: secrets.token_hex(16))
        self._store = claim_store
        self._facts = process_facts or current_process_facts
        self._turn_id = turn_id
        self._repo_dir = repo_dir
        self._holder_sink = holder_sink
        self._row_open_sink = row_open_sink
        self._alive = process_alive or process_matches
        self._state_root = state_root
        self._boot_id = boot_id or read_boot_id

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

        if self._store is not None:
            facts = self._facts()
            record = ClaimRecord(
                cc_session_uuid=cc_uuid,
                project=self._project,
                thread_id=thread_id,
                identity=identity,
                mindwire_session_id=token,
                hostname=facts.hostname,
                conductor_pid=facts.pid,
                conductor_create_time=facts.create_time,
                host_boot_time=facts.boot_time,
                turn_id=self._turn_id,
                repo_dir=self._repo_dir,
                created_at=utc_now_iso(),
            )
            try:
                self._store.write(record)
            except ClaimStoreRefused as exc:
                # No start was sent, so no row exists and there is nothing to end.
                claim = made(ClaimVerdict.UNDECLARED, detail=f"claim record not written: {exc}")
                self._log_claim(claim)
                return claim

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

        items, list_detail = await list_board_rows(self._mcp, self._project, identity)
        if items is None:
            claim = made(ClaimVerdict.UNREADABLE, detail=list_detail)
        else:
            claim = self._compare(items, made)
        if claim.verdict is ClaimVerdict.DUPLICATE:
            claim = self._classify_holders(claim)
        self._log_claim(claim)
        if not claim.may_spawn:
            await self.end(claim, END_REASON_DUPLICATE)
        return claim

    async def end(self, claim: SessionClaim, end_reason: str) -> bool:
        """Declare the end of ``claim``'s row. ``True`` when the row is confirmed ended.

        Confirmed means :func:`classify_end` read ``ENDED`` or ``ALREADY_ENDED``; only then is
        the claim record removed. Any other answer leaves the row and its record; the uuid is
        logged so a person can check it.
        """
        outcome, detail = await declare_end(
            self._mcp,
            project=self._project,
            cc_session_uuid=claim.cc_session_uuid,
            mindwire_session_id=claim.mindwire_session_id,
            identity=claim.identity,
            thread_id=claim.thread_id,
            end_reason=end_reason,
        )
        if outcome.row_ended:
            logger.info(
                "session_board.end uuid=%s thread=%s identity=%s reason=%s outcome=%s",
                claim.cc_session_uuid,
                claim.thread_id,
                claim.identity,
                end_reason,
                outcome.value,
            )
            self._forget(claim.cc_session_uuid)
            return True
        logger.warning(
            "session_board.end_unconfirmed uuid=%s thread=%s identity=%s reason=%s %s "
            "— row left open, needs a person to check",
            claim.cc_session_uuid,
            claim.thread_id,
            claim.identity,
            end_reason,
            detail,
        )
        return False

    def report_row_open(
        self,
        claim: SessionClaim,
        cause: str,
        exit_confirmed: bool | None = None,
        *,
        reason: str | None = None,
    ) -> None:
        """Log and hand to the sink one row this run leaves open (D-2). Never raises.

        Synchronous on purpose: it runs from ``Conductor.run``'s cleanup ``finally``, where a
        cancel must not cut it short. Pinned by
        tests/test_conductor_session_board_wiring.py::test_row_open_notice_has_no_token.
        ``reason`` (only for ``cleanup_incomplete``: how the end attempt ended, msg-13038 §1)
        goes to the log line only; the notice handed to the sink is unchanged.
        """
        logger.warning(
            "session_board.row_left_open uuid=%s thread=%s identity=%s cause=%s "
            "exit_confirmed=%s%s — needs a person to check",
            claim.cc_session_uuid,
            claim.thread_id,
            claim.identity,
            cause,
            exit_confirmed,
            "" if reason is None else f" reason={reason}",
        )
        if self._row_open_sink is None:
            return
        notice = RowOpenNotice(
            cc_session_uuid=claim.cc_session_uuid,
            project=self._project,
            thread_id=claim.thread_id,
            identity=claim.identity,
            cause=cause,
            exit_confirmed=exit_confirmed,
        )
        try:
            self._row_open_sink(notice)
        except Exception as exc:
            logger.warning(
                "session_board.row_open_notice_failed uuid=%s (%s)",
                claim.cc_session_uuid,
                type(exc).__name__,
            )

    def _forget(self, cc_uuid: str) -> None:
        if self._store is None:
            return
        try:
            self._store.delete(cc_uuid)
        except Exception as exc:
            # The row is ended; a record left behind is closed by recover (already_set).
            logger.warning(
                "session_board.record_not_removed uuid=%s (%s)", cc_uuid, type(exc).__name__
            )

    def _classify_holders(self, claim: SessionClaim) -> SessionClaim:
        classes: list[str] = []
        here = None
        for holder in claim.holders:
            record: ClaimRecord | None = None
            if self._store is not None:
                try:
                    record = self._store.load(holder)
                except Exception:
                    record = None
            if record is None:
                classes.append(HOLDER_UNKNOWN)
            else:
                if here is None:
                    here = self._facts().hostname
                classes.append(classify_holder_record(record, here=here, alive=self._alive))
            if classes[-1] != HOLDER_LOCAL_ALIVE and self._holder_sink is not None:
                notice = HolderNotice(
                    holder=holder,
                    classification=classes[-1],
                    project=self._project,
                    thread_id=claim.thread_id,
                    identity=claim.identity,
                    claimant=claim.cc_session_uuid,
                    hostname=record.hostname if record is not None else None,
                    turn_id=record.turn_id if record is not None else None,
                )
                try:
                    self._holder_sink(notice)
                except Exception as exc:
                    logger.warning(
                        "session_board.holder_notice_failed holder=%s (%s)",
                        holder,
                        type(exc).__name__,
                    )
        return replace(claim, holder_classes=tuple(classes))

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

    def _current_boot_id(self) -> str:
        """Never raises; an injected reader that fails or returns junk is ``unknown``."""
        try:
            value = self._boot_id()
        except Exception:
            return BOOT_ID_UNKNOWN
        if (
            not isinstance(value, str)
            or not value.strip()
            or any(c.isspace() for c in value.strip())
        ):
            return BOOT_ID_UNKNOWN
        return value.strip()

    def _current_host(self) -> str | None:
        """This host's name as :class:`ClaimRecord` records it; ``None`` when it cannot be read."""
        try:
            host = self._facts().hostname
        except Exception:
            return None
        return host if isinstance(host, str) and host.strip() else None

    def _log_claim(self, claim: SessionClaim) -> None:
        """One ``v=2`` line per claim. Every evidence field (``host`` / ``boot_id`` /
        ``state_root``) comes before the free-text ``detail``, which closes the line. Never
        raises for a field it cannot read: that field is ``-`` / ``unknown``. Pinned by
        ``tests/test_session_board_claim_log_fields.py``."""
        log = logger.info if claim.may_spawn else logger.warning
        log(
            "session_board.claim v=%s verdict=%s uuid=%s project=%s thread=%s identity=%s "
            "host=%s boot_id=%s state_root=%s holders=%s holder_classes=%s detail=%s",
            CLAIM_LINE_VERSION,
            claim.verdict.value,
            claim.cc_session_uuid,
            self._project,
            claim.thread_id,
            claim.identity,
            encode_state_root(self._current_host()),
            self._current_boot_id(),
            encode_state_root(resolve_existing_dir(self._state_root)),
            ",".join(claim.holders) or "-",
            ",".join(claim.holder_classes) or "-",
            claim.detail or "-",
        )


__all__ = [
    "CLAIM_LINE_VERSION",
    "END_ATTEMPTS",
    "END_REASON_DUPLICATE",
    "END_REASON_OPERATOR_RECOVERED",
    "END_REASON_RUN_ENDED",
    "HOLDER_CLASSES",
    "HOLDER_LOCAL_ALIVE",
    "HOLDER_LOCAL_DEAD",
    "HOLDER_UNKNOWN",
    "HOLDER_UUID_INVALID",
    "ROW_OPEN_CLEANUP_INCOMPLETE",
    "ROW_OPEN_END_UNCONFIRMED",
    "ROW_OPEN_EXIT_UNCONFIRMED",
    "ROW_OPEN_SPAWN_UNCONFIRMED",
    "SOURCE_LOOP",
    "START_ATTEMPTS",
    "TOOL_DECLARE",
    "TOOL_LIST",
    "ClaimVerdict",
    "EndOutcome",
    "HolderNotice",
    "RowOpenNotice",
    "SessionBoard",
    "SessionClaim",
    "classify_end",
    "classify_holder_record",
    "declare_end",
    "decode_state_root",
    "encode_state_root",
    "list_board_rows",
]
