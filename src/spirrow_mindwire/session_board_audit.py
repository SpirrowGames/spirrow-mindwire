"""``mindwire session-board-audit``: list loop rows that stayed open past any run (read only).

T-session-board-rows-leak-without-host-crash design v2 D-3 (Bohr msg-11948, go Einstein
msg-11949). A conductor that is killed from outside (no ``finally``) or a cleanup that could not
finish leaves its session-board row open, and the next launch of the same thread and identity
stops on ``duplicate``. This command finds those rows before that happens.

Per project it reads ``session_list`` once (:func:`~.conductor.session_board.list_board_rows`,
the reader the claim uses) and keeps the rows that are ``source=loop``, not ended, and started at
least ``[conductor].run_hard_budget_s`` + :data:`GRACE_S` ago — no run can still be inside its
budget then. Each row is classed from this host's claim record (``local_alive`` / ``local_dead``
/ ``unknown``, the holder classes). A project whose list cannot be read is named in
``unreadable``; the other projects are still read.

It closes nothing. It prints one ``MINDWIRE_SESSION_BOARD_AUDIT {json}`` line (no token: the
board's answer carries none and the claim record's token is never read into the output) and exits
0 once every project was attempted. The sweep turns the line into operator notices
(deploy/lib/SessionBoardAudit.ps1). Nothing here posts to a chatroom thread.

Pinned by tests/test_session_board_audit.py.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import socket
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .conductor.session_board import (
    SOURCE_LOOP,
    classify_holder_record,
    list_board_rows,
)
from .conductor.session_claim_store import ClaimRecord, ClaimStore, process_matches
from .magickit.client import McpToolCaller

AUDIT_PREFIX = "MINDWIRE_SESSION_BOARD_AUDIT "
#: One project's ``session_list`` read may take at most this long (PR #691 gate round 1 Obj-1).
PER_PROJECT_TIMEOUT_S = 20.0
#: All reads together may take at most this long, so the report is printed well inside the sweep's
#: 120 s bounded probe (deploy/run-conductor-scheduled.ps1 ``$SessionBoardAuditTimeoutSeconds``),
#: which also pays the uv start-up.
AUDIT_DEADLINE_S = 60.0
#: Added to ``[conductor].run_hard_budget_s``: a row older than both is past any run's life.
GRACE_S = 1800.0


@dataclass(frozen=True)
class OpenRow:
    uuid: str
    project: str
    thread_id: str
    identity: str
    started_at: str
    classification: str

    def to_json(self) -> dict[str, Any]:
        return {
            "uuid": self.uuid,
            "project": self.project,
            "thread": self.thread_id,
            "identity": self.identity,
            "started_at": self.started_at,
            "class": self.classification,
        }


def _parse_utc(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    # Parsing and UTC normalisation are one protected step: ``0001-01-01T00:00:00+01:00`` parses
    # but overflows on ``astimezone`` (PR #691 gate round 1 Obj-2). Either failure is an unreadable
    # time, which :func:`select_stale_rows` keeps. Pinned by
    # tests/test_session_board_audit.py::test_unnormalisable_started_at_is_kept_not_raised.
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def select_stale_rows(
    items: Iterable[Mapping[str, Any]], *, now: datetime, threshold_s: float
) -> list[Mapping[str, Any]]:
    """The loop rows not ended and started at least ``threshold_s`` before ``now``.

    A row whose ``started_at`` cannot be read is kept: its age is unknown, so it cannot be ruled
    out. Pinned by tests/test_session_board_audit.py::test_threshold_boundary and
    ::test_ended_and_non_loop_rows_are_excluded.
    """
    out: list[Mapping[str, Any]] = []
    for item in items:
        if item.get("source") != SOURCE_LOOP or item.get("ended_at") is not None:
            continue
        started = _parse_utc(item.get("started_at"))
        if started is not None and (now - started).total_seconds() < threshold_s:
            continue
        out.append(item)
    return out


async def audit(
    mcp: McpToolCaller,
    projects: Iterable[str],
    *,
    now: datetime,
    threshold_s: float,
    load_record: Callable[[str], ClaimRecord | None],
    here: str,
    alive: Callable[[int, float | None], bool],
    per_project_timeout_s: float = PER_PROJECT_TIMEOUT_S,
    deadline_s: float = AUDIT_DEADLINE_S,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """The audit row for ``projects``. Never raises for a board fault or an unreadable record.

    Each project's read is bounded by ``per_project_timeout_s`` and by what is left of
    ``deadline_s``; a read that runs out is ``unreadable`` (``list timed out``) and the next
    project is still read, and a project reached after the deadline is ``unreadable`` (``skipped:
    audit deadline``) without a read, so the rows already collected are always returned. Pinned by
    tests/test_session_board_audit.py::test_stalled_project_times_out_and_others_continue and
    ::test_projects_after_the_deadline_are_skipped_not_lost.
    """
    rows: list[OpenRow] = []
    unreadable: list[dict[str, str]] = []
    started = clock()
    for project in projects:
        remaining = deadline_s - (clock() - started)
        if remaining <= 0:
            unreadable.append({"project": project, "detail": "skipped: audit deadline"})
            continue
        try:
            async with asyncio.timeout(min(per_project_timeout_s, remaining)):
                items, detail = await list_board_rows(mcp, project)
        except TimeoutError:
            items, detail = None, "list timed out"
        if items is None:
            unreadable.append({"project": project, "detail": detail})
            continue
        for item in select_stale_rows(items, now=now, threshold_s=threshold_s):
            uuid = str(item.get("cc_session_uuid") or "")
            try:
                record = load_record(uuid) if uuid else None
            except Exception:
                record = None
            # classify_holder_record maps a missing record to HOLDER_UNKNOWN itself (PR #691 gate
            # round 2 Obj-2-5: one place for that rule).
            classification = classify_holder_record(record, here=here, alive=alive)
            rows.append(
                OpenRow(
                    uuid=uuid,
                    project=project,
                    thread_id=str(item.get("thread_id") or ""),
                    identity=str(item.get("identity") or ""),
                    started_at=str(item.get("started_at") or ""),
                    classification=classification,
                )
            )
    return {
        "now": now.isoformat(),
        "threshold_s": threshold_s,
        "rows": [r.to_json() for r in rows],
        "unreadable": unreadable,
    }


def add_parser(sub: Any) -> None:
    p = sub.add_parser(
        "session-board-audit",
        help="list loop rows still open past any run's budget (read only; closes nothing)",
    )
    p.add_argument("--project", action="append", required=True, help="project to read (repeat)")
    p.add_argument("--state-dir", type=Path, default=None, help="where this host's claims are")
    p.add_argument("--config", type=Path, default=None, help="mindwire.toml")


def run(args: argparse.Namespace) -> int:
    from .config import load_settings
    from .magickit.client import StreamableHttpChatroomMcp

    threshold = load_settings(args.config).conductor.run_hard_budget_s + GRACE_S
    store = ClaimStore(args.state_dir) if args.state_dir is not None else None

    def load_record(uuid: str) -> ClaimRecord | None:
        return store.load(uuid) if store is not None else None

    try:
        row = asyncio.run(
            audit(
                StreamableHttpChatroomMcp(),
                sorted(set(args.project)),
                now=datetime.now(UTC),
                threshold_s=threshold,
                load_record=load_record,
                here=socket.gethostname(),
                alive=process_matches,
            )
        )
    except Exception as exc:
        print(f"session-board-audit failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(AUDIT_PREFIX + json.dumps(row, ensure_ascii=True, sort_keys=True))
    return 0


__all__ = [
    "AUDIT_DEADLINE_S",
    "AUDIT_PREFIX",
    "GRACE_S",
    "PER_PROJECT_TIMEOUT_S",
    "OpenRow",
    "add_parser",
    "audit",
    "run",
    "select_stale_rows",
]
