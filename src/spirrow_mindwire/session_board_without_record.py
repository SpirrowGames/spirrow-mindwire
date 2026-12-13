"""Session-board rows with no claim record on this host: ``--list-open`` and the evidence dry-run.

T-session-board-recover-without-claim-store PR-B (design v3 msg-11741, go msg-11742; scope
msg-11998, go msg-11999; built on the shared board reader of PR #691 per msg-12027). Both are
READ ONLY: nothing here sends ``session_declare`` or any other write to the board, and nothing
posts to a chatroom thread — the json line is read by the operator who ran the command. Closing
such a row needs a Conclair-side operator path that does not exist yet (v2 Obj-1-3); until then
the dry-run only says whether the evidence would hold.

The tie between a board row and the run that claimed it is the run's own claim log line
(``session_board.claim verdict=clear uuid=<u> ... boot_id=<b> state_root=<s>``, written by
:meth:`~.conductor.session_board.SessionBoard._log_claim` into ``<data_dir>/logs/conductor-*.log``).
A board row carries no host, so "this row is this host's" means "this host's log holds a clear
claim line for its uuid" (or this host has its claim record).

Evidence of the dry-run (v3), each reported with its values:

1. ``row_open``: the row is on the board of ``--project``, not ended, ``source=loop``, and this
   host's log holds exactly one clear claim line for the uuid whose project / thread / identity
   match the row.
2. ``no_process``: no process names the uuid (the process list must be readable).
3. ``no_lease``: the claim line names a state root, ``--state-dir`` is that root, and the lease
   store there is readable and holds no lease on the row's thread. A lease records the thread
   but not the identity, so any lease on the thread refuses (stricter than thread + identity).
4. ``run_ended``: ``proven`` only when the claim line's boot id and this host's current boot id
   are both known Linux boot ids and differ. Anything else is ``unproven``: a line without
   ``boot_id=`` (claimed before this change), ``unknown`` on either side (Einstein's condition,
   msg-11742), the same boot, or a Windows ``win:`` value — whether the Windows ``BootId``
   tells two boots apart is not shown, so it is never evidence (msg-11998 item 2). The boot time
   and the row's ``started_at`` are printed as observations only; they never decide (Obj-2-1).

Pinned by tests/test_session_board_without_record.py.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .conductor.boot_id import BOOT_ID_UNKNOWN
from .conductor.session_board import (
    SOURCE_LOOP,
    ClaimVerdict,
    classify_holder_record,
    decode_state_root,
    list_board_rows,
)
from .conductor.session_claim_store import ClaimRecord
from .magickit.client import McpToolCaller
from .session_board_audit import AUDIT_DEADLINE_S, PER_PROJECT_TIMEOUT_S

LIST_OPEN_PREFIX = "MINDWIRE_SESSION_BOARD_LIST_OPEN "
DRY_RUN_PREFIX = "MINDWIRE_SESSION_BOARD_RECOVER_DRY_RUN "
#: Glob of the daily conductor logs under ``<data_dir>/logs`` (deploy/run-conductor-scheduled.ps1).
CONDUCTOR_LOG_GLOB = "conductor-*.log"
#: The Windows boot id prefix (:func:`~.conductor.boot_id.read_boot_id`).
WINDOWS_BOOT_ID_PREFIX = "win:"

RUN_ENDED_PROVEN = "proven"
RUN_ENDED_UNPROVEN = "unproven"

_CLAIM_RE = re.compile(
    r"session_board\.claim verdict=(?P<verdict>\S+) uuid=(?P<uuid>\S+) project=(?P<project>\S+) "
    r"thread=(?P<thread>\S+) identity=(?P<identity>\S+) "
)
_TAIL_RE = re.compile(r" boot_id=(?P<boot_id>\S+) state_root=(?P<state_root>\S+)\s*$")


@dataclass(frozen=True)
class ClaimLine:
    """One parsed claim log line. ``boot_id`` / ``state_root`` are ``None`` on a line written
    before they were added (or ``state_root=-``)."""

    verdict: str
    uuid: str
    project: str
    thread_id: str
    identity: str
    boot_id: str | None
    state_root: str | None
    source: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "uuid": self.uuid,
            "project": self.project,
            "thread": self.thread_id,
            "identity": self.identity,
            "boot_id": self.boot_id,
            "state_root": self.state_root,
            "log": self.source,
        }


def parse_claim_line(text: str, *, source: str = "") -> ClaimLine | None:
    """The claim line in ``text``, or ``None``. ``detail=`` is free text, so the two new fields
    are taken from the line's end only. Pinned by
    tests/test_session_board_without_record.py::test_parse_claim_line_old_and_new."""
    m = _CLAIM_RE.search(text)
    if m is None:
        return None
    tail = _TAIL_RE.search(text, m.end() - 1)
    boot_id = tail.group("boot_id") if tail else None
    state_root = decode_state_root(tail.group("state_root")) if tail else None
    return ClaimLine(
        verdict=m.group("verdict"),
        uuid=m.group("uuid"),
        project=m.group("project"),
        thread_id=m.group("thread"),
        identity=m.group("identity"),
        boot_id=boot_id,
        state_root=state_root,
        source=source,
    )


def read_claim_lines(log_dir: Path, uuids: set[str]) -> dict[str, list[ClaimLine]] | None:
    """Every claim line of ``uuids`` in this host's conductor logs; ``None`` when the log
    directory cannot be listed or a log cannot be read (never a silent "no line")."""
    found: dict[str, list[ClaimLine]] = {u: [] for u in uuids}
    try:
        if not log_dir.is_dir():
            return None
        paths = sorted(log_dir.glob(CONDUCTOR_LOG_GLOB))
        for path in paths:
            with path.open(encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    if "session_board.claim " not in raw:
                        continue
                    line = parse_claim_line(raw, source=path.name)
                    if line is not None and line.uuid in found:
                        found[line.uuid].append(line)
    except OSError:
        return None
    return found


def _clear_lines(lines: Iterable[ClaimLine]) -> list[ClaimLine]:
    return [ln for ln in lines if ln.verdict == ClaimVerdict.CLEAR.value]


def _known(boot_id: str | None) -> bool:
    return bool(boot_id) and boot_id != BOOT_ID_UNKNOWN


def run_ended_verdict(logged: str | None, current: str | None) -> tuple[str, str]:
    """Evidence 4: ``proven`` only for two known, different, non-Windows boot ids. Pinned by
    tests/test_session_board_without_record.py::test_run_ended_is_fail_closed."""
    if not _known(logged):
        return RUN_ENDED_UNPROVEN, "the claim line carries no known boot id"
    if not _known(current):
        return RUN_ENDED_UNPROVEN, "this host's current boot id is unknown"
    assert logged is not None and current is not None
    if logged.startswith(WINDOWS_BOOT_ID_PREFIX) or current.startswith(WINDOWS_BOOT_ID_PREFIX):
        return (
            RUN_ENDED_UNPROVEN,
            "a Windows BootId is not shown to tell two boots apart (msg-11998 item 2)",
        )
    if logged == current:
        return RUN_ENDED_UNPROVEN, "same boot as the claim"
    return RUN_ENDED_PROVEN, "boot id changed since the claim"


def _same_dir(a: Path | str, b: Path | str) -> bool:
    def norm(p: Path | str) -> str:
        return os.path.normcase(os.path.abspath(os.fspath(p))).rstrip("\\/")

    return norm(a) == norm(b)


# --- --list-open -------------------------------------------------------------------------------


async def list_open(
    mcp: McpToolCaller,
    projects: Iterable[str],
    *,
    claim_lines: Callable[[set[str]], dict[str, list[ClaimLine]] | None],
    load_record: Callable[[str], ClaimRecord | None],
    here: str,
    alive: Callable[[int, float | None], bool],
    per_project_timeout_s: float = PER_PROJECT_TIMEOUT_S,
    deadline_s: float = AUDIT_DEADLINE_S,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Every open loop row of ``projects`` that this host claimed, at any age. Never raises for a
    board fault, a log or a record that cannot be read.

    The reads are those of ``session-board-audit`` (:func:`~.conductor.session_board.
    list_board_rows`, the same per-project timeout and overall deadline, an ``unreadable`` entry
    per project that could not be read); the differences are no age filter, and only rows this
    host claimed go to ``rows``. A row is this host's when its claim record here names this host
    or this host's log holds a claim line for it. An open loop row with neither is listed under
    ``unattributed`` (another host's, or this host's with its log gone), so nothing open is
    hidden. ``logs_readable`` false means the log check could not run and every row without a
    record here is unattributed. Pinned by tests/test_session_board_without_record.py::
    test_list_open_splits_by_host_and_keeps_old_rows and ::test_list_open_project_timeout.
    """
    open_items: list[tuple[str, Mapping[str, Any]]] = []
    unreadable: list[dict[str, str]] = []
    started = clock()
    for project in projects:
        remaining = deadline_s - (clock() - started)
        if remaining <= 0:
            unreadable.append({"project": project, "detail": "skipped: list deadline"})
            continue
        try:
            async with asyncio.timeout(min(per_project_timeout_s, remaining)):
                items, detail = await list_board_rows(mcp, project)
        except TimeoutError:
            items, detail = None, "list timed out"
        if items is None:
            unreadable.append({"project": project, "detail": detail})
            continue
        for item in items:
            if item.get("source") == SOURCE_LOOP and item.get("ended_at") is None:
                open_items.append((project, item))
    uuids = {str(item.get("cc_session_uuid") or "") for _, item in open_items} - {""}
    lines = claim_lines(uuids)
    rows: list[dict[str, Any]] = []
    unattributed: list[dict[str, Any]] = []
    for project, item in open_items:
        uuid = str(item.get("cc_session_uuid") or "")
        try:
            record = load_record(uuid) if uuid else None
        except Exception:
            record = None
        own_lines = (lines or {}).get(uuid, [])
        last = own_lines[-1] if own_lines else None
        row = {
            "uuid": uuid,
            "project": project,
            "thread": str(item.get("thread_id") or ""),
            "identity": str(item.get("identity") or ""),
            "started_at": str(item.get("started_at") or ""),
            "class": classify_holder_record(record, here=here, alive=alive),
            "claim_record": record is not None and record.hostname == here,
            "claim_line": last.to_json() if last is not None else None,
        }
        (rows if row["claim_record"] or last is not None else unattributed).append(row)
    return {
        "host": here,
        "rows": rows,
        "unattributed": unattributed,
        "unreadable": unreadable,
        "logs_readable": lines is not None,
    }


# --- --without-claim-record --dry-run ----------------------------------------------------------


@dataclass(frozen=True)
class DryRunChecks:
    """The machine reads of the dry-run, injectable for tests."""

    #: The uuid's claim lines in this host's logs; ``None`` when the logs cannot be read.
    claim_lines: Callable[[str], list[ClaimLine] | None]
    #: pids naming the uuid; ``None`` when the process list cannot be read.
    naming: Callable[[str], list[int] | None]
    #: Thread ids of every held lease in the store at the given root; ``None`` when unreadable.
    lease_threads: Callable[[Path], set[str] | None]
    #: This host's boot id (``unknown`` when it cannot be read).
    current_boot_id: Callable[[], str]
    #: This host's boot time (epoch seconds), an observation only; ``None`` when unknown.
    boot_time: Callable[[], float | None]


def lease_threads_at(root: Path) -> set[str] | None:
    """Thread ids of every held lease in ``root``'s lease store; ``None`` when it is not there or
    cannot be read."""
    from .clone_slot_lease import LeaseStore

    if not root.is_dir():
        return None
    try:
        return {lease.thread_id for lease in LeaseStore(root).all_leases()}
    except Exception:
        return None


def _evidence(holds: bool, detail: str, **values: Any) -> dict[str, Any]:
    return {"holds": holds, "detail": detail, **values}


async def dry_run(
    mcp: McpToolCaller,
    *,
    project: str,
    uuid: str,
    state_dir: Path,
    checks: DryRunChecks,
) -> dict[str, Any]:
    """Check evidence 1-4 for ``uuid`` and report each with its values. Never writes anything and
    never raises for a fault it can name: an unreadable source is a failed item, not an error.

    ``would_close`` is true only when every item holds (``run_ended`` ``proven``); this path
    still closes nothing. Pinned by tests/test_session_board_without_record.py (every refusal
    case, and ``test_dry_run_never_writes`` with a spy on every MCP call).
    """
    evidence: dict[str, dict[str, Any]] = {}

    # 1. row_open --------------------------------------------------------------------------
    items, detail = await list_board_rows(mcp, project)
    row: Mapping[str, Any] | None = None
    if items is not None:
        row = next((i for i in items if str(i.get("cc_session_uuid") or "") == uuid), None)
    lines = checks.claim_lines(uuid)
    clear = _clear_lines(lines or [])
    line = clear[0] if len(clear) == 1 else None
    if items is None:
        evidence["row_open"] = _evidence(False, f"board not readable ({detail})")
    elif row is None:
        evidence["row_open"] = _evidence(False, "no row with this uuid on the board")
    elif row.get("ended_at") is not None:
        evidence["row_open"] = _evidence(False, "the row is ended", ended_at=row.get("ended_at"))
    elif row.get("source") != SOURCE_LOOP:
        evidence["row_open"] = _evidence(False, f"source is {row.get('source')!r}, not loop")
    elif lines is None:
        evidence["row_open"] = _evidence(False, "this host's conductor logs could not be read")
    elif len(clear) != 1:
        evidence["row_open"] = _evidence(
            False, f"{len(clear)} clear claim lines for the uuid in this host's logs (need 1)"
        )
    else:
        assert line is not None
        want = (project, str(row.get("thread_id") or ""), str(row.get("identity") or ""))
        got = (line.project, line.thread_id, line.identity)
        if want != got:
            evidence["row_open"] = _evidence(
                False, f"the claim line names {got}, the row {want}", claim_line=line.to_json()
            )
        else:
            evidence["row_open"] = _evidence(True, "open loop row claimed on this host")
    if row is not None:
        evidence["row_open"]["row"] = {
            "thread": row.get("thread_id"),
            "identity": row.get("identity"),
            "source": row.get("source"),
            "started_at": row.get("started_at"),
            "ended_at": row.get("ended_at"),
        }
    if line is not None:
        evidence["row_open"]["claim_line"] = line.to_json()

    # 2. no_process ------------------------------------------------------------------------
    naming = checks.naming(uuid)
    if naming is None:
        evidence["no_process"] = _evidence(False, "the process list could not be read")
    elif naming:
        evidence["no_process"] = _evidence(
            False, "process(es) still name this session", pids=sorted(naming)
        )
    else:
        evidence["no_process"] = _evidence(True, "no process names the uuid", pids=[])

    # 3. no_lease --------------------------------------------------------------------------
    root = line.state_root if line is not None else None
    if line is None:
        evidence["no_lease"] = _evidence(False, "no single clear claim line to name the state root")
    elif root is None:
        evidence["no_lease"] = _evidence(False, "the claim line names no state root")
    elif not _same_dir(root, state_dir):
        evidence["no_lease"] = _evidence(
            False,
            "--state-dir is not the run's state root",
            state_root=root,
            state_dir=str(state_dir),
        )
    else:
        threads = checks.lease_threads(Path(root))
        thread = line.thread_id
        if threads is None:
            evidence["no_lease"] = _evidence(
                False, "the lease store could not be read", state_root=root
            )
        elif thread in threads:
            evidence["no_lease"] = _evidence(
                False, f"a lease on thread {thread} is held", state_root=root
            )
        else:
            evidence["no_lease"] = _evidence(True, "no lease on the thread", state_root=root)

    # 4. run_ended -------------------------------------------------------------------------
    logged = line.boot_id if line is not None else None
    try:
        current = checks.current_boot_id()
    except Exception:
        current = BOOT_ID_UNKNOWN
    verdict, why = run_ended_verdict(logged, current)
    try:
        boot_time = checks.boot_time()
    except Exception:
        boot_time = None
    evidence["run_ended"] = _evidence(
        verdict == RUN_ENDED_PROVEN,
        why,
        run_ended=verdict,
        logged_boot_id=logged,
        current_boot_id=current,
        observed={
            "boot_time": (
                datetime.fromtimestamp(boot_time, UTC).isoformat() if boot_time else None
            ),
            "row_started_at": row.get("started_at") if row is not None else None,
            "note": "observation only, never evidence (v3 Obj-2-1)",
        },
    )

    would_close = all(e["holds"] for e in evidence.values())
    return {
        "uuid": uuid,
        "project": project,
        "state_dir": str(state_dir),
        "dry_run": True,
        "would_close": would_close,
        "failed": [name for name, e in evidence.items() if not e["holds"]],
        "evidence": evidence,
    }


# --- the CLI half (``mindwire session-board-recover --list-open`` / ``--without-claim-record``) --


def _default_log_dir(state_dir: Path) -> Path:
    """``<data_dir>/logs`` beside ``<data_dir>/state``, where the sweep writes conductor-*.log."""
    return state_dir.parent / "logs"


def run_read_only(args: Any, projects: list[str]) -> int:
    """Run ``--list-open`` or ``--without-claim-record --dry-run``. Exit 0: listed, or every
    piece of evidence holds; 2: refused (a bad flag combination, or evidence that does not
    hold); 1: the command itself failed. Never writes to the board. Pinned by
    tests/test_session_board_without_record.py::test_cli_flag_combinations."""
    import json
    import socket
    import sys

    from .conductor.boot_id import read_boot_id
    from .conductor.session_claim_store import (
        ClaimStore,
        current_process_facts,
        process_matches,
        processes_naming,
    )
    from .magickit.client import StreamableHttpChatroomMcp

    def refuse(msg: str) -> int:
        print(f"session-board-recover: {msg}", file=sys.stderr)
        return 2

    if args.list_open and args.without_claim_record:
        return refuse("--list-open and --without-claim-record are separate commands")
    if not projects:
        return refuse("--project is required")
    log_dir: Path = args.log_dir or _default_log_dir(args.state_dir)
    if args.list_open:
        store = ClaimStore(args.state_dir)

        def load_record(uuid: str) -> ClaimRecord | None:
            return store.load(uuid)

        try:
            report = asyncio.run(
                list_open(
                    StreamableHttpChatroomMcp(),
                    sorted(set(projects)),
                    claim_lines=lambda uuids: read_claim_lines(log_dir, uuids),
                    load_record=load_record,
                    here=socket.gethostname(),
                    alive=process_matches,
                )
            )
        except Exception as exc:
            name = type(exc).__name__
            print(f"session-board-recover --list-open failed: {name}", file=sys.stderr)
            return 1
        print(LIST_OPEN_PREFIX + json.dumps(report, ensure_ascii=True, sort_keys=True))
        return 0
    if not args.dry_run:
        return refuse(
            "--without-claim-record has no closing path yet (the Conclair operator path is not "
            "built): run it with --dry-run"
        )
    if args.uuid is None or len(projects) != 1:
        return refuse("--without-claim-record needs --uuid and exactly one --project")

    def lines_of(uuid: str) -> list[ClaimLine] | None:
        found = read_claim_lines(log_dir, {uuid})
        return None if found is None else found[uuid]

    checks = DryRunChecks(
        claim_lines=lines_of,
        naming=processes_naming,
        lease_threads=lease_threads_at,
        current_boot_id=read_boot_id,
        boot_time=lambda: current_process_facts().boot_time,
    )
    try:
        report = asyncio.run(
            dry_run(
                StreamableHttpChatroomMcp(),
                project=projects[0],
                uuid=args.uuid,
                state_dir=args.state_dir,
                checks=checks,
            )
        )
    except Exception as exc:
        print(f"session-board-recover --dry-run failed: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(DRY_RUN_PREFIX + json.dumps(report, ensure_ascii=True, sort_keys=True))
    return 0 if report["would_close"] else 2


__all__ = [
    "CONDUCTOR_LOG_GLOB",
    "DRY_RUN_PREFIX",
    "LIST_OPEN_PREFIX",
    "RUN_ENDED_PROVEN",
    "RUN_ENDED_UNPROVEN",
    "ClaimLine",
    "DryRunChecks",
    "dry_run",
    "lease_threads_at",
    "list_open",
    "parse_claim_line",
    "read_claim_lines",
    "run_ended_verdict",
    "run_read_only",
]
