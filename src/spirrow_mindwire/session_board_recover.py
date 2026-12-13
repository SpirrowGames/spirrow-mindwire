"""``mindwire session-board-recover``: close a session-board row whose turn is gone.

T-session-board-row-orphaned-by-host-crash-blocks-thread-forever, design v1 D-3, v2 Obj-1-3,
v3 Obj-2-1/2-2.

The operator's way back for a row this host opened and never closed — a conductor that died (power
loss, BSOD, a kill) with its claim open. The pair of ``mindwire slot-recover``, and run by it for
the same turn (:func:`recover_turn_rows`).

``--confirm-no-process`` says the operator checked that the turn's WHOLE process tree is gone —
the conductor, and the claude CLI and anything it started — not only the conductor (v2 Obj-1-3,
msg-10817). It is always required. Even with it, the row is left alone (``refused``, exit 2,
nothing touched) when:

* there is no readable claim record for the uuid on this host (the record holds the row's private
  token; without it the row cannot be closed from here — ask Conclair, never bypass the token);
* the record was written on another host;
* the conductor that claimed the row is alive (same pid AND same creation time);
* a process's command line names the uuid (the CLI runs with ``--session-id <uuid>``), or the
  process list cannot be read;
* a slot lease of the record's turn is still held (``job_containment_unverified`` included), or
  the lease file cannot be read: run ``mindwire slot-recover`` for that slot instead, which closes
  the row after it returns the slot.

Otherwise it sends ``session_declare kind=end end_reason=operator_recovered`` with the record's
token. Success (``recovered``, exit 0, the record removed) is :class:`~.conductor.session_board.
EndOutcome` ``ENDED`` or ``ALREADY_ENDED`` only; any other answer is ``failed`` (exit 1) and the
record stays, so the command can simply be run again. Pinned by
``tests/test_session_board_recover.py``.

Nothing here posts to a chatroom thread; the json line is read by the operator who ran it.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .conductor.session_board import END_REASON_OPERATOR_RECOVERED, declare_end
from .conductor.session_claim_store import (
    ClaimStore,
    ClaimStoreRefused,
    process_matches,
    processes_naming,
)
from .magickit.client import McpToolCaller

RECOVER_PREFIX = "MINDWIRE_SESSION_BOARD_RECOVER "
EXIT_RECOVERED = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2


class RecoverOutcome(StrEnum):
    RECOVERED = "recovered"
    REFUSED = "refused"
    FAILED = "failed"


@dataclass(frozen=True)
class RecoverResult:
    outcome: RecoverOutcome
    uuid: str
    detail: str = ""
    project: str | None = None
    thread_id: str | None = None
    identity: str | None = None
    turn_id: str | None = None

    @property
    def exit_code(self) -> int:
        return {
            RecoverOutcome.RECOVERED: EXIT_RECOVERED,
            RecoverOutcome.REFUSED: EXIT_REFUSED,
            RecoverOutcome.FAILED: EXIT_FAILED,
        }[self.outcome]

    def to_json(self) -> dict[str, Any]:
        return {
            "outcome": self.outcome.value,
            "uuid": self.uuid,
            "detail": self.detail,
            "project": self.project,
            "thread": self.thread_id,
            "identity": self.identity,
            "turn_id": self.turn_id,
        }


@dataclass(frozen=True)
class RecoverChecks:
    """The machine checks, injectable for tests. Production: :func:`default_checks`."""

    hostname: Callable[[], str]
    alive: Callable[[int, float | None], bool]
    naming: Callable[[str], list[int] | None]
    #: Turn ids of every slot lease still held (any state); ``None`` when unreadable.
    held_turns: Callable[[], set[str] | None]


def held_turns_of(state_dir: Path) -> Callable[[], set[str] | None]:
    def read() -> set[str] | None:
        from .clone_slot_lease import LeaseStore

        try:
            return {lease.turn_id for lease in LeaseStore(state_dir).all_leases()}
        except Exception:
            return None

    return read


def default_checks(state_dir: Path) -> RecoverChecks:
    return RecoverChecks(
        hostname=socket.gethostname,
        alive=process_matches,
        naming=processes_naming,
        held_turns=held_turns_of(state_dir),
    )


async def recover_row(
    *,
    store: ClaimStore,
    uuid: str,
    confirm_no_process: bool,
    mcp_factory: Callable[[], McpToolCaller],
    checks: RecoverChecks,
    project: str | None = None,
    skip_lease_check_for: str | None = None,
) -> RecoverResult:
    """Close one row from its claim record, or say why not. Never raises.

    ``skip_lease_check_for`` is the turn whose slot ``slot-recover`` has just returned under the
    same ``--confirm-no-process``; every other check still runs.
    """

    def refused(detail: str, **kw: Any) -> RecoverResult:
        return RecoverResult(RecoverOutcome.REFUSED, uuid, detail, **kw)

    if not confirm_no_process:
        return refused(
            "--confirm-no-process is required: check that the turn's whole process tree "
            "(conductor, claude CLI and its children) is gone"
        )
    try:
        record = store.load(uuid)
    except ClaimStoreRefused as exc:
        return refused(f"claim record not usable: {exc}")
    if record is None:
        return refused(
            "no claim record on this host: the row's token is not here, so it cannot be closed "
            "from mindwire (check the row on Conclair's session board)"
        )
    about = {
        "project": record.project,
        "thread_id": record.thread_id,
        "identity": record.identity,
        "turn_id": record.turn_id,
    }
    if project is not None and project != record.project:
        return refused(f"the record is for project {record.project!r}", **about)
    here = checks.hostname()
    if record.hostname != here:
        return refused(f"the record was written on {record.hostname!r}, not {here!r}", **about)
    if record.conductor_pid is not None and checks.alive(
        record.conductor_pid, record.conductor_create_time
    ):
        return refused(f"the claiming conductor (pid {record.conductor_pid}) is alive", **about)
    naming = checks.naming(uuid)
    if naming is None:
        return refused("the process list could not be read", **about)
    if naming:
        pids = ",".join(str(p) for p in sorted(naming))
        return refused(f"process(es) {pids} still name this session", **about)
    if record.turn_id is not None and record.turn_id != skip_lease_check_for:
        held = checks.held_turns()
        if held is None:
            return refused("the slot lease file could not be read", **about)
        if record.turn_id in held:
            return refused(
                f"the slot lease of turn {record.turn_id} is still held: run `mindwire "
                "slot-recover` for that slot (it closes this row after returning the slot)",
                **about,
            )
    try:
        mcp = mcp_factory()
    except Exception as exc:
        return RecoverResult(
            RecoverOutcome.FAILED, uuid, f"magickit not reachable ({type(exc).__name__})", **about
        )
    outcome, detail = await declare_end(
        mcp,
        project=record.project,
        cc_session_uuid=record.cc_session_uuid,
        mindwire_session_id=record.mindwire_session_id,
        identity=record.identity,
        thread_id=record.thread_id,
        end_reason=END_REASON_OPERATOR_RECOVERED,
    )
    if not outcome.row_ended:
        return RecoverResult(
            RecoverOutcome.FAILED, uuid, f"end not confirmed ({detail}); record kept", **about
        )
    try:
        store.delete(uuid)
    except OSError as exc:
        return RecoverResult(
            RecoverOutcome.FAILED,
            uuid,
            f"row ended ({outcome.value}) but the record was not removed ({type(exc).__name__}); "
            "run again",
            **about,
        )
    return RecoverResult(RecoverOutcome.RECOVERED, uuid, outcome.value, **about)


async def recover_turn_rows(
    *,
    store: ClaimStore,
    turn_id: str,
    mcp_factory: Callable[[], McpToolCaller],
    checks: RecoverChecks,
) -> list[RecoverResult]:
    """Every row whose record names ``turn_id``, for ``slot-recover`` after it returned the slot.

    A claims directory that exists but cannot be verified is one ``refused`` result (uuid ``*``),
    never a silent nothing. So is a record file that cannot be read: its turn is unknown, so it
    may be this turn's row, and complete recovery of the turn is not established — it is a
    ``refused`` result under its uuid, never skipped (PR #657 gate round 1 objection 3; pinned by
    ``tests/test_session_board_recover.py::test_turn_rows_reports_an_unreadable_record``).
    """
    try:
        store.verify()
    except ClaimStoreRefused as exc:
        return [RecoverResult(RecoverOutcome.REFUSED, "*", f"claim records not usable: {exc}")]
    results = []
    for entry in store.entries():
        record = entry.record
        if record is None:
            results.append(
                RecoverResult(
                    RecoverOutcome.REFUSED,
                    entry.cc_session_uuid,
                    f"claim record not usable ({entry.error}); its turn is unknown, so recovery "
                    f"of every row of turn {turn_id} is not established — check the row on "
                    "Conclair's session board",
                    turn_id=None,
                )
            )
            continue
        if record.turn_id != turn_id:
            continue
        results.append(
            await recover_row(
                store=store,
                uuid=record.cc_session_uuid,
                confirm_no_process=True,
                mcp_factory=mcp_factory,
                checks=checks,
                skip_lease_check_for=turn_id,
            )
        )
    return results


def _production_mcp() -> McpToolCaller:
    from .magickit.client import StreamableHttpChatroomMcp

    return StreamableHttpChatroomMcp()


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "session-board-recover",
        help="close a session-board row whose turn is gone (operator; after checking that no "
        "process of the turn is left)",
    )
    p.add_argument("--state-dir", required=True, type=Path)
    p.add_argument("--uuid", default=None, help="the row's cc_session_uuid")
    p.add_argument(
        "--project",
        action="append",
        default=None,
        help="refuse unless the record is this project's; with --list-open, a project to read "
        "(repeat); required by --without-claim-record",
    )
    p.add_argument(
        "--list-open",
        action="store_true",
        help="list the open loop rows this host claimed, at any age (read only)",
    )
    p.add_argument(
        "--without-claim-record",
        action="store_true",
        help="check the end evidence of a row with no claim record here (needs --dry-run)",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="with --without-claim-record: report each piece of evidence, write nothing",
    )
    p.add_argument(
        "--log-dir",
        type=Path,
        default=None,
        help="where this host's conductor-*.log are (default: <state-dir>/../logs)",
    )
    p.add_argument(
        "--confirm-no-process",
        action="store_true",
        help="you checked that the turn's whole process tree (conductor, claude CLI, children) "
        "is gone",
    )


def run(args: argparse.Namespace) -> int:
    projects: list[str] = list(args.project or [])
    if args.list_open or args.without_claim_record:
        from .session_board_without_record import run_read_only

        return run_read_only(args, projects)
    if args.dry_run:
        print("session-board-recover: --dry-run needs --without-claim-record", file=sys.stderr)
        return EXIT_REFUSED
    if args.uuid is None or len(projects) > 1:
        print("session-board-recover: --uuid is required, --project at most once", file=sys.stderr)
        return EXIT_REFUSED
    res = asyncio.run(
        recover_row(
            store=ClaimStore(args.state_dir),
            uuid=args.uuid,
            confirm_no_process=args.confirm_no_process,
            mcp_factory=_production_mcp,
            checks=default_checks(args.state_dir),
            project=projects[0] if projects else None,
        )
    )
    print(RECOVER_PREFIX + json.dumps(res.to_json(), ensure_ascii=False, sort_keys=True))
    if res.outcome is not RecoverOutcome.RECOVERED:
        print(f"session-board-recover {res.outcome.value}: {res.detail}", file=sys.stderr)
    return res.exit_code


def recover_after_slot(state_dir: Path, turn_id: str) -> int:
    """``slot-recover``'s second half: close the turn's rows. Prints one line per row; returns
    ``0`` when every row was recovered (or there was none), else ``1``."""
    results = asyncio.run(
        recover_turn_rows(
            store=ClaimStore(state_dir),
            turn_id=turn_id,
            mcp_factory=_production_mcp,
            checks=default_checks(state_dir),
        )
    )
    for res in results:
        print(RECOVER_PREFIX + json.dumps(res.to_json(), ensure_ascii=False, sort_keys=True))
        if res.outcome is not RecoverOutcome.RECOVERED:
            print(f"session-board-recover {res.outcome.value}: {res.detail}", file=sys.stderr)
    return 0 if all(r.outcome is RecoverOutcome.RECOVERED for r in results) else 1


__all__ = [
    "EXIT_FAILED",
    "EXIT_RECOVERED",
    "EXIT_REFUSED",
    "RECOVER_PREFIX",
    "RecoverChecks",
    "RecoverOutcome",
    "RecoverResult",
    "add_parser",
    "default_checks",
    "recover_after_slot",
    "recover_row",
    "recover_turn_rows",
    "run",
]
