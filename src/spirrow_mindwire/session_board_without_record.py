"""Session-board rows with no claim record on this host: ``--list-open`` and the evidence dry-run.

T-session-board-recover-without-claim-store PR-B (design v3 msg-11741, go msg-11742; scope
msg-11998, go msg-11999; built on the shared board reader of PR #691 per msg-12027). Both are
READ ONLY: nothing here sends ``session_declare`` or any other write to the board, and nothing
posts to a chatroom thread — the json line is read by the operator who ran the command. Closing
such a row needs a Conclair-side operator path that does not exist yet (v2 Obj-1-3); until then
the dry-run only says whether the evidence would hold.

The tie between a board row and the run that claimed it is the run's own claim log line,
written by :meth:`~.conductor.session_board.SessionBoard._log_claim` into
``<data_dir>/logs/conductor-*.log`` through the loop runner's ``logging.basicConfig`` default
format::

    INFO:spirrow_mindwire.conductor.session_board:session_board.claim v=2 verdict=clear uuid=<u>
        project=<p> thread=<t> identity=<i> host=<h> boot_id=<b> state_root=<s> holders=..
        holder_classes=.. detail=<free text>

(one line). A line is read only when it starts with that logger prefix, so a message of another
logger that quotes a claim line is not a claim (gate round 1 Obj-2, ruling msg-12153 item 2b).
Only a ``v=2`` line supplies ``host`` / ``boot_id`` / ``state_root``; a line written before
``v=2`` existed is read for listing attribution only and its evidence fields are ``None``
(item 2c). A board row carries no host, so "this row is this host's" means "this host's log
holds a clear claim line for its uuid" (or this host has its claim record); a ``v=2`` line whose
``host`` is not this host's name attributes nothing (item 3).

Evidence of the dry-run (v3), each reported with its values:

1. ``row_open``: the row is on the board of ``--project``, not ended, ``source=loop``, and this
   host's log holds exactly one clear claim line for the uuid, a ``v=2`` line whose ``host`` is
   this host's name and whose project / thread / identity match the row.
2. ``no_process``: no process names the uuid (the process list must be readable).
3. ``no_lease``: the claim line names an absolute state root, ``--state-dir`` is that root, and
   the lease store there is readable (read without a lock and without writing,
   :func:`lease_threads_at`) and holds no lease on the row's thread. A lease records the thread
   but not the identity, so any lease on the thread refuses (stricter than thread + identity).
4. ``run_ended``: ``proven`` only when the claim line's boot id and this host's current boot id
   both parse as Linux boot uuids (:func:`~.conductor.boot_id.parse_linux_boot_id`) and differ
   as uuids. Anything else is ``unproven``: a line without ``boot_id=`` (claimed before ``v=2``),
   ``unknown`` on either side (Einstein's condition, msg-11742), a malformed or truncated value
   (ruling msg-12153 item 1), the same boot, or a Windows ``win:`` value — whether the Windows
   ``BootId`` tells two boots apart is not shown, so it is never evidence (msg-11998 item 2).
   The boot time and the row's ``started_at`` are printed as observations only; they never
   decide (Obj-2-1).

Pinned by tests/test_session_board_without_record.py.
"""

from __future__ import annotations

import asyncio
import fnmatch
import json
import os
import re
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .conductor.boot_id import BOOT_ID_UNKNOWN, parse_linux_boot_id
from .conductor.session_board import (
    CLAIM_LINE_VERSION,
    SOURCE_LOOP,
    ClaimVerdict,
    classify_holder_record,
    decode_state_root,
    list_board_rows,
    resolve_existing_dir,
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

#: The start of a claim line: ``logging.basicConfig``'s default ``%(levelname)s:%(name)s:``
#: prefix for the session board's logger (it logs claims at INFO or WARNING), then the event.
#: Copied from a real line of this host's ``conductor-2026-12-14.log`` (ruling msg-12153 item 2b).
_CLAIM_PREFIX = r"(?:INFO|WARNING):spirrow_mindwire\.conductor\.session_board:session_board\.claim "
_CLAIM_V2_RE = re.compile(
    _CLAIM_PREFIX + rf"v={CLAIM_LINE_VERSION} "
    r"verdict=(?P<verdict>\S+) uuid=(?P<uuid>\S+) project=(?P<project>\S+) "
    r"thread=(?P<thread>\S+) identity=(?P<identity>\S+) host=(?P<host>\S+) "
    r"boot_id=(?P<boot_id>\S+) state_root=(?P<state_root>\S+) "
    r"holders=\S+ holder_classes=\S+ detail="
)
#: A line written before ``v=2``: attribution only, no evidence field (item 2c).
_CLAIM_LEGACY_RE = re.compile(
    _CLAIM_PREFIX + r"verdict=(?P<verdict>\S+) uuid=(?P<uuid>\S+) project=(?P<project>\S+) "
    r"thread=(?P<thread>\S+) identity=(?P<identity>\S+) holders="
)


@dataclass(frozen=True)
class ClaimLine:
    """One parsed claim log line. ``host`` / ``boot_id`` / ``state_root`` come only from a
    ``v=2`` line (``evidence`` true); they are ``None`` on a legacy line, and ``host`` /
    ``state_root`` are ``None`` for ``-``."""

    verdict: str
    uuid: str
    project: str
    thread_id: str
    identity: str
    boot_id: str | None
    state_root: str | None
    source: str = ""
    host: str | None = None
    evidence: bool = False

    def to_json(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict,
            "uuid": self.uuid,
            "project": self.project,
            "thread": self.thread_id,
            "identity": self.identity,
            "v2": self.evidence,
            "host": self.host,
            "boot_id": self.boot_id,
            "state_root": self.state_root,
            "log": self.source,
        }


def parse_claim_line(text: str, *, source: str = "") -> ClaimLine | None:
    """The claim line ``text`` is, or ``None``.

    The line must start with the session board logger's prefix (item 2b). A ``v=2`` line gives
    every field, all of them before the free-text ``detail``; a legacy line gives the
    attribution fields only, whatever its ``detail`` holds (item 2c). Pinned by
    tests/test_session_board_without_record.py::test_parse_claim_line_v2_and_legacy and
    ::test_parse_claim_line_refuses_quotes_and_legacy_suffixes.
    """
    text = text.rstrip("\r\n")
    m = _CLAIM_V2_RE.match(text)
    if m is not None:
        return ClaimLine(
            verdict=m.group("verdict"),
            uuid=m.group("uuid"),
            project=m.group("project"),
            thread_id=m.group("thread"),
            identity=m.group("identity"),
            boot_id=m.group("boot_id"),
            state_root=decode_state_root(m.group("state_root")),
            source=source,
            host=decode_state_root(m.group("host")),
            evidence=True,
        )
    m = _CLAIM_LEGACY_RE.match(text)
    if m is None:
        return None
    return ClaimLine(
        verdict=m.group("verdict"),
        uuid=m.group("uuid"),
        project=m.group("project"),
        thread_id=m.group("thread"),
        identity=m.group("identity"),
        boot_id=None,
        state_root=None,
        source=source,
    )


def read_claim_lines(log_dir: Path, uuids: set[str]) -> dict[str, list[ClaimLine]] | None:
    """Every claim line of ``uuids`` in this host's conductor logs; ``None`` when the log
    directory cannot be listed or a log cannot be read (never a silent "no line").

    The directory is listed with :func:`os.scandir`, which raises when it cannot be enumerated
    (``Path.glob`` swallows that error: gate round 1 Obj-6, ruling msg-12153 item 6). Pinned by
    tests/test_session_board_without_record.py::test_read_claim_lines_unlistable_dir_is_unreadable.
    """
    found: dict[str, list[ClaimLine]] = {u: [] for u in uuids}
    try:
        with os.scandir(log_dir) as entries:
            names = sorted(e.name for e in entries if fnmatch.fnmatch(e.name, CONDUCTOR_LOG_GLOB))
        for name in names:
            with (log_dir / name).open(encoding="utf-8", errors="replace") as fh:
                for raw in fh:
                    if "session_board.claim " not in raw:
                        continue
                    line = parse_claim_line(raw, source=name)
                    if line is not None and line.uuid in found:
                        found[line.uuid].append(line)
    except OSError:
        return None
    return found


def _clear_lines(lines: Iterable[ClaimLine]) -> list[ClaimLine]:
    return [ln for ln in lines if ln.verdict == ClaimVerdict.CLEAR.value]


def run_ended_verdict(logged: str | None, current: str | None) -> tuple[str, str]:
    """Evidence 4: ``proven`` only when both values parse as Linux boot uuids and differ as
    uuids (ruling msg-12153 item 1). Pinned by
    tests/test_session_board_without_record.py::test_run_ended_is_fail_closed."""
    if logged is None or logged == BOOT_ID_UNKNOWN:
        return RUN_ENDED_UNPROVEN, "the claim line carries no known boot id"
    if current is None or current == BOOT_ID_UNKNOWN or not current:
        return RUN_ENDED_UNPROVEN, "this host's current boot id is unknown"
    if logged.startswith(WINDOWS_BOOT_ID_PREFIX) or current.startswith(WINDOWS_BOOT_ID_PREFIX):
        return (
            RUN_ENDED_UNPROVEN,
            "a Windows BootId is not shown to tell two boots apart (msg-11998 item 2)",
        )
    then, now = parse_linux_boot_id(logged), parse_linux_boot_id(current)
    if then is None:
        return RUN_ENDED_UNPROVEN, "the claim line's boot id is not a Linux boot uuid"
    if now is None:
        return RUN_ENDED_UNPROVEN, "this host's current boot id is not a Linux boot uuid"
    if then == now:
        return RUN_ENDED_UNPROVEN, "same boot as the claim"
    return RUN_ENDED_PROVEN, "boot id changed since the claim"


def _same_dir(a: Path | str, b: Path | str) -> bool:
    """Two ``resolve_existing_dir`` results name one directory only if the strings are equal
    with nothing folded and the kernel stats them to the same file; an error is "no" (gate
    round 5 of #696, msg-12224: case folding made two directories compare equal).

    The positive guarantee covers only spellings that resolve to an identical string. Where the
    platform's ``realpath`` does not canonicalize case (e.g. a case-insensitive,
    case-preserving POSIX filesystem such as default macOS APFS), two spellings of one directory
    can resolve to different strings; those are refused, conservatively, and ``no_lease`` fails
    closed (gate round 6 of #696, msg-12236 fix_cut; Takahito's ruling msg-12238)."""
    if os.fspath(a) != os.fspath(b):
        return False
    try:
        return os.path.samestat(os.stat(a), os.stat(b))
    except (OSError, ValueError):
        return False


def _attributes(line: ClaimLine, here: str) -> bool:
    """A clear line attributes its row to this host unless it is a ``v=2`` line naming another
    host (a legacy line names none and still attributes: ruling msg-12153 items 2c / 3)."""
    return line.verdict == ClaimVerdict.CLEAR.value and (not line.evidence or line.host == here)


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
    or this host's log holds a clear claim line for it that does not name another host (a
    ``duplicate`` / ``undeclared`` line never attributes: ruling msg-12153 item 4). An open
    loop row with neither is listed under ``unattributed`` (another host's, or this host's with
    its log gone), so nothing open is hidden. ``logs_readable`` false means the log check could
    not run and every row without a record here is unattributed. Pinned by
    tests/test_session_board_without_record.py::test_list_open_splits_by_host_and_keeps_old_rows,
    ::test_list_open_attributes_only_clear_lines and ::test_list_open_project_timeout.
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
        own_lines = [ln for ln in (lines or {}).get(uuid, []) if _attributes(ln, here)]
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
    #: This host's name, as a ``v=2`` claim line's ``host=`` records it.
    hostname: Callable[[], str]


def lease_threads_at(root: Path) -> set[str] | None:
    """Thread ids of every held lease in ``root``'s lease store; ``None`` when it cannot be shown.

    READ ONLY (ruling msg-12153 item 8): no lock, no ``mkdir``, no write — ``LeaseStore``'s own
    reads take the lock and write the file back, and treat a missing file as an empty store.
    Writers replace the file whole (mkstemp + ``os.replace``), so one plain read sees a complete
    snapshot. A missing file, unreadable or non-object JSON, a wrong ``version``, a ``repos``
    that is not an object, and any repo, ``slots`` or slot entry that is not an object, or a
    held slot that is not a valid lease, give ``None`` (fail closed). A slot entry without
    ``state`` is a free slot, as :meth:`LeaseStore.all_leases` reads it. Pinned by
    tests/test_session_board_without_record.py::test_lease_threads_at_real_store and
    ::test_lease_threads_at_writes_nothing.
    """
    from .clone_slot_lease import LEASES_FILE, SCHEMA_VERSION, Lease, LeaseError

    try:
        data = json.loads((root / LEASES_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    version = data.get("version")
    # ``type(...) is int``: JSON ``true`` and ``1.0`` compare equal to 1 (gate round 2 Obj-3).
    if type(version) is not int or version != SCHEMA_VERSION:
        return None
    repos = data.get("repos")
    if not isinstance(repos, dict):
        return None
    threads: set[str] = set()
    for repo, r in repos.items():
        if not isinstance(r, dict):
            return None
        slots = r.get("slots", {})
        if not isinstance(slots, dict):
            return None
        for raw in slots.values():
            if not isinstance(raw, dict):
                return None
            if "state" not in raw:
                continue
            try:
                threads.add(Lease.from_json(str(repo), raw).thread_id)
            except LeaseError:
                return None
    return threads


#: Stated in every dry-run report (Takahito's ruling, msg-12180): a claim line whose ``host``
#: equals this host's name is taken to come from this machine. Nothing checks that no other
#: machine has the same name; SpirrowGames/spirrow-mindwire#700 tracks a machine identity.
HOST_PREMISE = (
    "hostnames are assumed unique within the deployment: a claim line naming this host's "
    "name is taken to come from this machine (no machine id is checked; "
    "SpirrowGames/spirrow-mindwire#700)"
)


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
    try:
        here: str | None = checks.hostname()
    except Exception:
        here = None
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
        if not line.evidence:
            evidence["row_open"] = _evidence(
                False,
                "the claim line predates v=2: attribution only, it names no host",
                claim_line=line.to_json(),
            )
        elif not here or line.host != here:
            evidence["row_open"] = _evidence(
                False,
                "the claim line's host is not this host",
                claim_host=line.host,
                this_host=here,
            )
        elif want != got:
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
    # Only a v=2 line from this host speaks for the run's state root and boot (items 2c / 3).
    if line is not None and not (line.evidence and here and line.host == here):
        line = None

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
        evidence["no_lease"] = _evidence(
            False, "no single clear v=2 claim line of this host to name the state root"
        )
    elif root is None:
        evidence["no_lease"] = _evidence(False, "the claim line names no state root")
    elif not os.path.isabs(root):
        evidence["no_lease"] = _evidence(
            False, "the claim line's state root is not absolute", state_root=root
        )
    elif (real_root := resolve_existing_dir(root)) is None or (
        real_dir := resolve_existing_dir(state_dir)
    ) is None:
        evidence["no_lease"] = _evidence(
            False,
            "the state root or --state-dir could not be resolved",
            state_root=root,
            state_dir=str(state_dir),
        )
    elif not _same_dir(real_root, real_dir):
        evidence["no_lease"] = _evidence(
            False,
            "--state-dir is not the run's state root",
            state_root=root,
            state_dir=str(state_dir),
            resolved_state_root=real_root,
            resolved_state_dir=real_dir,
        )
    else:
        # Read the directory that was compared, not the logged spelling (ruling msg-12192 1b).
        threads = checks.lease_threads(Path(real_root))
        thread = line.thread_id
        where = {"state_root": root, "resolved_state_root": real_root}
        if threads is None:
            evidence["no_lease"] = _evidence(False, "the lease store could not be read", **where)
        elif thread in threads:
            evidence["no_lease"] = _evidence(False, f"a lease on thread {thread} is held", **where)
        else:
            evidence["no_lease"] = _evidence(True, "no lease on the thread", **where)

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
        "host_premise": HOST_PREMISE,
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
        hostname=socket.gethostname,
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
