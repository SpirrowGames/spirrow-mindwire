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
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .conductor.session_board import (
    HOLDER_UNKNOWN,
    SOURCE_LOOP,
    classify_holder_record,
    list_board_rows,
)
from .conductor.session_claim_store import ClaimRecord, ClaimStore, process_matches
from .magickit.client import McpToolCaller

AUDIT_PREFIX = "MINDWIRE_SESSION_BOARD_AUDIT "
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
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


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
) -> dict[str, Any]:
    """The audit row for ``projects``. Never raises for a board fault or an unreadable record."""
    rows: list[OpenRow] = []
    unreadable: list[dict[str, str]] = []
    for project in projects:
        items, detail = await list_board_rows(mcp, project)
        if items is None:
            unreadable.append({"project": project, "detail": detail})
            continue
        for item in select_stale_rows(items, now=now, threshold_s=threshold_s):
            uuid = str(item.get("cc_session_uuid") or "")
            try:
                record = load_record(uuid) if uuid else None
            except Exception:
                record = None
            classification = (
                classify_holder_record(record, here=here, alive=alive)
                if record is not None
                else HOLDER_UNKNOWN
            )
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


__all__ = ["AUDIT_PREFIX", "GRACE_S", "OpenRow", "add_parser", "audit", "run", "select_stale_rows"]
