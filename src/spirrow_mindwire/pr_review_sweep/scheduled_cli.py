"""CLI for the scheduled PR-review sweep: one run, its record, the latch, the digest lines.

T-pr-review-threads-outlive-their-prs msg-11654 §3-§5 (run record, cap, latch), revised by
msg-11660 / msg-11703 and ruling A (msg-11684). The tick itself is
:func:`~spirrow_mindwire.pr_review_sweep.scheduled.run_scheduled_tick`.

    python -m spirrow_mindwire.pr_review_sweep.scheduled_cli run --config <file> [--enable]
    python -m spirrow_mindwire.pr_review_sweep.scheduled_cli show
    python -m spirrow_mindwire.pr_review_sweep.scheduled_cli clear-latch --by <name> --reason <text>

Files, all under ``--state-dir`` (default ``<data_dir>/state/pr_review_sweep_scheduled``):

* ``<project>.json`` -- per-ledger retry state, the same format Phase 2 uses. Written only
  by a run that was allowed to close.
* ``runs/<YYYY-MM-DD>.jsonl`` -- **the run record** (msg-11654 §3): one JSON line per run,
  dated by the run's UTC start. It names every ledger closed as
  ``{project, thread_id, pr, merged_head}``, every thread not closed with its class, and
  every stop. Written for every run, dry or not, stopped or not.
* ``latch.json`` -- **the latch** (msg-11654 §5). A run that stops sets it. While it is set,
  every run is a dry run. A latch file that cannot be read counts as set (fail-closed).
* ``latch-log.jsonl`` -- one line per set and per clear. ``clear-latch`` is the only way
  to clear it, and it records who cleared it and why. The clear line is written and
  flushed to disk before the latch is replaced, so a cleared latch always has its line
  (:func:`clear_latch`).
* ``running.json`` -- ``{run_id, started_at}``, written before the tick and removed only
  after the run record is appended. A run that finds one left behind knows the previous
  run did not finish (killed by the bounded probe, say): it sets the latch with
  ``run <id> did not finish`` and runs dry (gate round 3 #3).
* **the last run record** is read before every run. A stopped run whose latch could not be
  written says so with ``latch_missing: true``; the next run that finds that record (or
  finds the last record unreadable) sets the latch naming it and runs dry. So a stopped run
  whose marker and latch both failed still makes the next run dry, and ``clear-latch`` is
  the recovery: after it, the latest record is the run that set the latch, so nothing
  re-latches (PR #709 gate round 2 #1, :func:`last_record`).
* ``lock`` -- an OS lock (:class:`StateLock`, ``stall_ledger.lock.LedgerLock``) held for
  the whole of ``run`` and of ``clear-latch``, so a run's latch set and a clear never
  interleave (gate round 3 #8, round 4 #4). The OS releases it when the holder dies.

``run --enable`` closes passing ledgers when the latch is clear (msg-12199 flip, follow-up
of #683). Records written by #683 may carry ``enable_refused``; ``show`` still prints it.

Reader surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): this module posts to no chatroom
thread; Phase 2's close into each passing ledger is the only chatroom write. The operator
reads the run record through the daily digest section that ``show`` builds (surface (1), a
durable operator log).

Exit codes of ``run``: 0 ran clean; 1 the run failed with an exception (recorded, latch
set); 2 bad arguments or config (no run, nothing written); 3 the run stopped (latch set),
or another run or clear holds the lock (nothing written, no record printed); 4 the latch,
the run record or the run marker could not be written (each was still attempted; see
stderr). ``clear-latch`` exits 2 when there is nothing to clear, 3 when the lock is held,
and 4 when its log line or the latch could not be written (the latch is then still set).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.config import DEFAULT_DATA_DIR
from spirrow_mindwire.filesystem.atomic import atomic_write_text
from spirrow_mindwire.stall_ledger.lock import LedgerLock

from .config import SweepConfig, SweepConfigError, load_sweep_config
from .phase2 import (
    DEFAULT_ROLE,
    Phase2Report,
    Phase2Settings,
    State,
    dump_state,
    load_state,
)
from .scheduled import ScheduledInputs, repo_key, stop_reasons

#: msg-11654 §4: at most 10 closes per run. This is the ceiling, not only the default: a
#: scheduled run refuses any cap outside 1..10 (:func:`check_scheduled_cap`).
DEFAULT_SCHEDULED_MAX_ATTEMPTS = 10
SCHEDULED_MAX_ATTEMPTS_CEILING = 10
#: The author every scheduled close declares. The ledgers' owner (``phase2.DEFAULT_AUTHOR``)
#: holds no role and is refused; the manual closes of msg-11608 used this pair.
DEFAULT_SCHEDULED_AUTHOR = "Heisenberg"

LATCH_FILE = "latch.json"
LATCH_LOG_FILE = "latch-log.jsonl"
RUNS_DIR = "runs"
RUNNING_FILE = "running.json"
LOCK_FILE = "lock"

#: msg-12199: True once every close-path fix (gate round 3 #2-#5, #8; round 4 #4) is in.
#: Pinned by ``tests/test_pr_review_sweep_scheduled_cli.py::test_enable_closes_a_passing_ledger``.
SCHEDULED_CLOSE_SHIPPED = True


class LockHeldError(Exception):
    """Another run or clear holds the state directory's lock."""


class StateLock:
    """The state directory's lock, held for the whole of a run or a clear (round 3 #8).

    Non-blocking: entering raises :class:`LockHeldError` when it is held. Pinned by
    ``tests/test_pr_review_sweep_scheduled_cli.py::test_held_lock_blocks_run_and_clear``.
    """

    def __init__(self, state_dir: Path) -> None:
        self._lock = LedgerLock(state_dir / LOCK_FILE)

    def __enter__(self) -> StateLock:
        if not self._lock.acquire({"pid": os.getpid(), "started_at": _iso(datetime.now(UTC))}):
            raise LockHeldError("another run or clear holds the lock")
        return self

    def __exit__(self, *exc: object) -> None:
        self._lock.release({"released_at": _iso(datetime.now(UTC))})


def check_scheduled_cap(max_attempts: int) -> None:
    """Raise ``ValueError`` for a per-run cap outside 1..10 (msg-11654 §4).

    Pinned by ``::test_cap_above_ten_is_refused``
    (both ``run_once`` and ``main``).
    """
    if (
        isinstance(max_attempts, bool)
        or not isinstance(max_attempts, int)
        or not 1 <= max_attempts <= SCHEDULED_MAX_ATTEMPTS_CEILING
    ):
        raise ValueError(
            f"scheduled max_attempts must be 1..{SCHEDULED_MAX_ATTEMPTS_CEILING}, "
            f"got {max_attempts!r}"
        )


def default_state_dir() -> Path:
    return DEFAULT_DATA_DIR / "state" / "pr_review_sweep_scheduled"


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


# --- latch --------------------------------------------------------------------------------


def read_latch(state_dir: Path) -> dict[str, Any] | None:
    """The latch if set, else ``None``. Unreadable or malformed counts as set (fail-closed).

    Pinned by ``::test_corrupt_latch_counts_as_set``.
    """
    path = state_dir / LATCH_FILE
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except (OSError, UnicodeDecodeError) as exc:
        # UnicodeDecodeError is a ValueError, not an OSError (objection 6, msg-12171).
        # Pinned by ``::test_invalid_utf8_latch_counts_as_set_and_can_be_cleared``.
        return {"set": True, "reasons": [f"latch file unreadable: {exc}"]}
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        return {"set": True, "reasons": [f"latch file is not JSON: {exc}"]}
    if not isinstance(payload, dict) or not isinstance(payload.get("set"), bool):
        return {"set": True, "reasons": ["latch file has an unknown shape"]}
    return payload if payload["set"] else None


def _append_line(path: Path, record: dict[str, Any]) -> None:
    """Append one JSON line, flushed and fsynced.

    A file whose last byte is not a newline ends in a potentially incomplete line an
    interrupted append left (a truncated fragment, or a whole record missing only its
    newline): that tail is kept as its own line and the new record starts on a fresh one,
    so it stays independently parseable (PR #709 gate round 1 #3; pinned by
    ``tests/test_pr_review_sweep_scheduled_cli.py::test_append_after_a_truncated_tail_starts_a_new_line``).
    A failure raises ``OSError`` and may leave a complete or partial line behind.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(record, ensure_ascii=True, sort_keys=True) + "\n"
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        size = 0
    if size:
        with path.open("rb") as fh:
            fh.seek(size - 1)
            if fh.read(1) != b"\n":
                line = "\n" + line
    with path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write(line)
        fh.flush()
        os.fsync(fh.fileno())


def set_latch(state_dir: Path, run_id: str, now: datetime, reasons: list[str]) -> None:
    latch = {"set": True, "run_id": run_id, "set_at": _iso(now), "reasons": reasons}
    atomic_write_text(state_dir / LATCH_FILE, json.dumps(latch, ensure_ascii=True, indent=2))
    _append_line(state_dir / LATCH_LOG_FILE, {"action": "set", **latch})


def clear_latch(state_dir: Path, by: str, reason: str, now: datetime) -> dict[str, Any]:
    """Clear a set latch and log it. Raises ``ValueError`` when nothing is set or input is blank.

    Under :class:`StateLock` (:class:`LockHeldError` when held), so a latch a run sets
    cannot be lost to an interleaved clear: read, append the clear line (flushed and
    fsynced), and only then replace the latch. Any failure raises ``OSError`` with the
    latch still set. The log may then hold a complete or partial clear line with no clear
    behind it (a failed fsync comes after the write; a failed replace after the append);
    the latch file, not the log, says whether runs are dry (round 4 #4, msg-12384;
    PR #709 gate round 1 #4). Pinned by
    ``tests/test_pr_review_sweep_scheduled_cli.py::test_clear_latch_write_failure_keeps_the_latch``
    and ``::test_set_and_clear_serialize_in_either_order``.
    """
    if not by.strip() or not reason.strip():
        raise ValueError("clear-latch needs a non-empty --by and --reason")
    state_dir.mkdir(parents=True, exist_ok=True)
    with StateLock(state_dir):
        return _clear_latch_locked(state_dir, by, reason, now)


def _clear_latch_locked(state_dir: Path, by: str, reason: str, now: datetime) -> dict[str, Any]:
    latch = read_latch(state_dir)
    if latch is None:
        raise ValueError("the latch is not set")
    entry = {
        "action": "clear",
        "cleared_at": _iso(now),
        "by": by.strip(),
        "reason": reason.strip(),
        "latch": latch,
    }
    _append_line(state_dir / LATCH_LOG_FILE, entry)
    cleared = {"set": False, "cleared_at": entry["cleared_at"], "by": entry["by"]}
    atomic_write_text(state_dir / LATCH_FILE, json.dumps(cleared, ensure_ascii=True, indent=2))
    return entry


# --- state --------------------------------------------------------------------------------


def read_state(state_dir: Path, projects: tuple[str, ...]) -> tuple[State, list[str]]:
    state: State = {}
    warnings: list[str] = []
    for project in projects:
        path = state_dir / f"{project}.json"
        try:
            text: str | None = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            text = None
        except OSError as exc:
            warnings.append(f"{project}: cannot read state file, treated as empty: {exc}")
            text = None
        part, warning = load_state(project, text)
        state.update(part)
        if warning:
            warnings.append(warning)
    return state, warnings


def write_state(state_dir: Path, projects: tuple[str, ...], state: State) -> None:
    for project in projects:
        atomic_write_text(state_dir / f"{project}.json", dump_state(project, state) + "\n")


# --- the run record ------------------------------------------------------------------------


def build_record(
    report: Phase2Report | None,
    *,
    run_id: str,
    started_at: datetime,
    ended_at: datetime,
    requested_enable: bool,
    latched_before: dict[str, Any] | None,
    stops: list[str],
    warnings: list[str],
) -> dict[str, Any]:
    """One run's record (msg-11654 §3).

    ``report`` is the tick's report, complete or as far as the tick got before it raised:
    either way every close it made is listed. ``None`` only when no report exists at all.
    """
    closed: list[dict[str, Any]] = []
    refused: list[dict[str, Any]] = []
    not_closed: list[dict[str, Any]] = []
    if report is not None:
        closed = [
            {
                "project": a.row.project,
                "thread_id": a.row.thread_id,
                "pr": a.row.pr,
                "merged_head": a.row.head_sha,
            }
            for a in report.closed
        ]
        refused = [
            {
                "project": a.row.project,
                "thread_id": a.row.thread_id,
                "pr": a.row.pr,
                "error_type": a.error_type,
                "observed_status": a.observed_status,
            }
            for a in report.refused
        ]
        closed_keys = {(c["project"], c["thread_id"]) for c in closed}
        not_closed = [
            {k: e[k] for k in ("project", "thread_id", "class", "reason", "pr")}
            for e in (report.preclassified or [])
            if (e["project"], e["thread_id"]) not in closed_keys
        ]
    return {
        "run_id": run_id,
        "started_at": _iso(started_at),
        "ended_at": _iso(ended_at),
        "requested_enable": requested_enable,
        "closing": bool(report is not None and report.settings.enabled),
        "attempted": 0 if report is None else len(report.attempts),
        "latched_before": latched_before,
        "closed": closed,
        "refused": refused,
        "not_closed": not_closed,
        "not_closed_counts": dict(sorted(Counter(e["class"] for e in not_closed).items())),
        "not_reached": (
            []
            if report is None
            else [
                {"project": r.project, "thread_id": r.thread_id, "why": why.value}
                for r, why in report.not_reached
            ]
        ),
        "stopped": bool(stops),
        "stops": stops,
        "warnings": warnings,
    }


def append_record(state_dir: Path, record: dict[str, Any], started_at: datetime) -> Path:
    path = state_dir / RUNS_DIR / f"{started_at.astimezone(UTC):%Y-%m-%d}.jsonl"
    _append_line(path, record)
    return path


def last_record(state_dir: Path) -> tuple[dict[str, Any] | None, str | None]:
    """The latest run record and ``None``, or ``None`` and why it could not be read.

    The latest record is the last non-blank line of the latest ``runs/*.jsonl``. No
    ``runs/`` directory, or no record in it, is ``(None, None)``; a ``runs/`` that exists
    but cannot be listed is a problem, not an empty history (PR #709 gate round 3 #1:
    ``Path.glob`` swallows scanning errors, ``os.scandir`` does not); file names match
    ``*.jsonl`` with the platform's case rule, as ``Path.glob`` did (round 4 #1, pinned by
    ``::test_record_discovery_matches_glob_case_rule``). Only the last line is
    decoded, so a damaged byte earlier in the file does not hide a later record (round 3
    #2). Pinned by
    ``tests/test_pr_review_sweep_scheduled_cli.py::test_unreadable_last_record_latches_and_makes_the_run_dry``
    and ``::test_unlistable_runs_dir_latches_and_makes_the_run_dry``.
    """
    runs = state_dir / RUNS_DIR
    try:
        with os.scandir(runs) as it:
            # ``Path.match`` keeps ``Path.glob``'s platform case rule: on Windows a
            # ``2026-12-09.JSONL`` is a record too (PR #709 gate round 4 #1).
            files = sorted(
                Path(e.path) for e in it if Path(e.name).match("*.jsonl") and e.is_file()
            )
    except FileNotFoundError:
        return None, None
    except OSError as exc:
        return None, f"run records unreadable: {exc}"
    for path in reversed(files):
        try:
            data = path.read_bytes()
        except OSError as exc:
            return None, f"{path.name}: unreadable: {exc}"
        lines = [line for line in data.split(b"\n") if line.strip()]
        if not lines:
            continue
        try:
            record = json.loads(lines[-1].decode("utf-8"))
        except UnicodeDecodeError:
            return None, f"{path.name}: last record is not UTF-8"
        except json.JSONDecodeError:
            return None, f"{path.name}: last record is not JSON"
        if not isinstance(record, dict):
            return None, f"{path.name}: last record is not an object"
        return record, None
    return None, None


def _previous_run_stops(state_dir: Path) -> list[str]:
    """The stop the last run record calls for: its latch was never written, or it cannot
    be read (fail-closed). Records without ``latch_missing`` (written before PR #709) call
    for none. Pinned by
    ``tests/test_pr_review_sweep_scheduled_cli.py::test_marker_and_latch_failures_together_make_the_next_run_dry``.
    """
    previous, problem = last_record(state_dir)
    if problem is not None:
        return [f"last run record unreadable: {problem}"]
    if previous is not None and previous.get("latch_missing") is True:
        return [f"run {previous.get('run_id', '?')} stopped but its latch was not written"]
    return []


# --- one run -------------------------------------------------------------------------------

#: A tick fills the :class:`Phase2Report` it is given, in place. ``run_once`` owns that
#: report, so the attempts a tick made before raising are not lost.
Tick = Callable[
    [ScheduledInputs, State, datetime, Phase2Settings, Phase2Report], Awaitable[Phase2Report]
]


async def run_once(
    tick: Tick,
    config: SweepConfig,
    state_dir: Path,
    *,
    requested_enable: bool,
    max_attempts: int,
    author: str,
    role: str,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> tuple[dict[str, Any], Path | None]:
    """Run one scheduled tick and record it. Never raises for a failed tick.

    The latch is read first: a set latch turns the run into a dry run
    (``::test_set_latch_makes_the_run_dry``).
    Any stop, or an exception from the tick, sets it
    (``::test_stop_sets_the_latch``).
    A tick that raises after closing a ledger still has that close in the record and its
    retry state written
    (``::test_exception_after_a_close_keeps_the_close_in_the_record``).
    A cap outside 1..10 raises ``ValueError`` before anything is read or written.

    Gate round 3 (msg-12171), all in ``tests/test_pr_review_sweep_scheduled_cli.py``:

    * the whole run holds :class:`StateLock`; a held lock raises :class:`LockHeldError`
      with nothing written (#8, ``::test_held_lock_blocks_run_and_clear``);
    * a ``running.json`` left by an earlier run sets the latch and makes this run dry; this
      run writes its own before the tick and removes it only after its record is appended
      (#3, ``::test_leftover_marker_latches_and_makes_the_run_dry``);
    * a last run record that says its stop's latch was not written, or that cannot be
      read, sets the latch and makes this run dry (PR #709 gate round 2 #1,
      ``::test_marker_and_latch_failures_together_make_the_next_run_dry``);
    * a failed retry-state write is a stop, and the latch and the record are each attempted
      on their own; what failed is in ``record["persist_errors"]`` (#2,
      ``::test_latch_and_record_failures_are_each_attempted_and_exit_nonzero``). ``path``
      is ``None`` when the record could not be appended.
    """
    check_scheduled_cap(max_attempts)
    state_dir.mkdir(parents=True, exist_ok=True)
    with StateLock(state_dir):
        return await _run_once_locked(
            tick,
            config,
            state_dir,
            requested_enable=requested_enable,
            max_attempts=max_attempts,
            author=author,
            role=role,
            now=now,
        )


def _read_marker_run_id(path: Path) -> str:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return f"? (marker unreadable: {exc})"
    run_id = payload.get("run_id") if isinstance(payload, dict) else None
    return run_id if isinstance(run_id, str) and run_id else "? (marker has no run_id)"


async def _run_once_locked(
    tick: Tick,
    config: SweepConfig,
    state_dir: Path,
    *,
    requested_enable: bool,
    max_attempts: int,
    author: str,
    role: str,
    now: Callable[[], datetime],
) -> tuple[dict[str, Any], Path | None]:
    started_at = now()
    run_id = f"{started_at.astimezone(UTC):%Y%m%dT%H%M%SZ}-{uuid.uuid4().hex[:8]}"
    stops: list[str] = []
    persist_errors: list[str] = []
    marker = state_dir / RUNNING_FILE
    # The stops the latch on disk already carries for this run (set before the tick).
    latched_stops: list[str] = []
    pre_stops: list[str] = []
    if marker.exists():
        # The lock is ours, so the run that wrote this marker is not running: it died.
        pre_stops.append(f"run {_read_marker_run_id(marker)} did not finish")
    pre_stops.extend(_previous_run_stops(state_dir))
    if pre_stops:
        stops.extend(pre_stops)
        try:
            set_latch(state_dir, run_id, started_at, list(pre_stops))
            latched_stops = list(pre_stops)
        except OSError as exc:
            persist_errors.append(f"latch write failed: {exc}")
    latched = read_latch(state_dir)
    try:
        atomic_write_text(
            marker,
            json.dumps({"run_id": run_id, "started_at": _iso(started_at)}, ensure_ascii=True),
        )
    except OSError as exc:
        # A stop and a persist failure: exit 4 (PR #709 gate round 1 #2).
        stops.append(f"run marker write failed: {exc}")
        persist_errors.append(f"run marker write failed: {exc}")
    enabled = SCHEDULED_CLOSE_SHIPPED and requested_enable and latched is None and not stops
    projects = tuple(e.project for e in config.entries)
    settings = Phase2Settings(
        enabled=enabled, max_attempts=max_attempts, author=author, role=role, run_id=run_id
    )
    inputs = ScheduledInputs(
        projects,
        frozenset((d.project, d.thread_id) for d in config.design_threads),
        repos=frozenset(repo_key(e.owner, e.repo) for e in config.entries),
    )
    state, warnings = read_state(state_dir, projects)
    report = Phase2Report(settings=settings, now=started_at, rows=[])
    report.state = dict(state)
    tick_stops: list[str] = []
    try:
        await tick(inputs, state, started_at, settings, report)
    except Exception as exc:
        tick_stops.append(f"exception: {type(exc).__name__}: {exc}")
    stops = stops + stop_reasons(report) + tick_stops
    warnings.extend(report.warnings)
    if enabled:
        try:
            write_state(state_dir, projects, report.state)
        except OSError as exc:
            stops.append(f"state write failed: {exc}")
    ended_at = now()
    record = build_record(
        report,
        run_id=run_id,
        started_at=started_at,
        ended_at=ended_at,
        requested_enable=requested_enable,
        latched_before=latched,
        stops=stops,
        warnings=warnings,
    )
    # A stopped run must leave a latch. Skip the second write when the latch set before the
    # tick already names every stop (gate round 1 #5).
    latch_ok = not stops or stops == latched_stops
    if stops and not latch_ok:
        try:
            set_latch(state_dir, run_id, ended_at, stops)
            latch_ok = True
        except OSError as exc:
            persist_errors.append(f"latch write failed: {exc}")
    # Read by the next run before it may close (PR #709 gate round 2 #1).
    record["latch_missing"] = not latch_ok
    record["persist_errors"] = list(persist_errors)
    path: Path | None
    try:
        path = append_record(state_dir, record, started_at)
    except OSError as exc:
        path = None
        persist_errors.append(f"record append failed: {exc}")
    # The marker goes only when the record is on disk AND a stopped run's latch is set:
    # otherwise the next run finds it, latches and runs dry (PR #709 gate round 1 #1;
    # ``::test_latch_and_record_failures_are_each_attempted_and_exit_nonzero``).
    if path is not None and latch_ok:
        try:
            marker.unlink(missing_ok=True)
        except OSError as exc:
            persist_errors.append(f"run marker removal failed: {exc}")
    record["persist_errors"] = list(persist_errors)
    return record, path


# --- digest lines ---------------------------------------------------------------------------


def _read_records(state_dir: Path, since: datetime, now: datetime) -> tuple[list[Any], list[str]]:
    records: list[Any] = []
    problems: list[str] = []
    day = since.astimezone(UTC).date()
    while day <= now.astimezone(UTC).date():
        path = state_dir / RUNS_DIR / f"{day:%Y-%m-%d}.jsonl"
        day += timedelta(days=1)
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError:
            continue
        except OSError as exc:
            problems.append(f"{path.name}: unreadable: {exc}")
            continue
        for number, line in enumerate(text.splitlines(), 1):
            if not line.strip():
                continue
            try:
                record = json.loads(line)
                started = datetime.fromisoformat(record["started_at"])
            except (json.JSONDecodeError, KeyError, TypeError, ValueError):
                problems.append(f"{path.name}:{number}: unreadable record")
                continue
            if since <= started <= now:
                records.append(record)
    return records, problems


def digest_lines(
    state_dir: Path, now: datetime, window: timedelta = timedelta(hours=24)
) -> list[str]:
    """The daily digest's PR-review sweep rows for the last ``window``. Never empty.

    A window with no run says so, so a run that did not happen is visible
    (``::test_show_says_no_runs``).
    """
    records, problems = _read_records(state_dir, now - window, now)
    lines: list[str] = []
    if not records:
        lines.append("no runs in the last 24h")
    for r in records:
        mode = "close" if r.get("closing") else "dry run"
        counts = ", ".join(f"{k} {v}" for k, v in (r.get("not_closed_counts") or {}).items())
        lines.append(
            f"{r.get('run_id')} ({mode}): closed {len(r.get('closed') or [])}, "
            f"not closed {len(r.get('not_closed') or [])}" + (f" [{counts}]" if counts else "")
        )
        for c in r.get("closed") or []:
            head = str(c.get("merged_head") or "")[:12]
            lines.append(f"  closed {c.get('project')}/{c.get('thread_id')} {c.get('pr')} {head}")
        for stop in r.get("stops") or []:
            lines.append(f"  STOP: {stop}")
        if r.get("latch_missing"):
            lines.append("  LATCH NOT WRITTEN: the next run sets it and runs dry")
        if r.get("enable_refused"):  # only records written by #683 carry it
            lines.append(f"  enable refused: {r['enable_refused']}")
    latch = read_latch(state_dir)
    if latch is not None:
        lines.append(
            f"LATCH SET since {latch.get('set_at', '?')} (run {latch.get('run_id', '?')}): "
            "runs are dry until cleared"
        )
    lines.extend(f"record problem: {p}" for p in problems)
    lines.append(f"records: {state_dir / RUNS_DIR}")
    return lines


# --- argv ----------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="pr_review_sweep.scheduled_cli")
    parser.add_argument("--state-dir", default=None)
    sub = parser.add_subparsers(dest="command", required=True)
    run = sub.add_parser("run", help="one scheduled run")
    run.add_argument("--config", required=True, help="pr_review_sweep.json")
    run.add_argument("--url", default=None, help="magickit MCP URL (default: env/in-code)")
    run.add_argument(
        "--enable", action="store_true", help="close passing ledgers unless the latch is set"
    )
    run.add_argument("--max-attempts", type=int, default=DEFAULT_SCHEDULED_MAX_ATTEMPTS)
    run.add_argument("--author", default=DEFAULT_SCHEDULED_AUTHOR)
    run.add_argument("--role", default=DEFAULT_ROLE)
    sub.add_parser("show", help="print the digest rows for the last 24h")
    clear = sub.add_parser(
        "clear-latch", help="clear the latch under the lock; the clear is logged first"
    )
    clear.add_argument("--by", required=True)
    clear.add_argument("--reason", required=True)
    return parser


def _live_tick(url: str | None) -> Tick:  # pragma: no cover - needs magickit and GitHub
    from spirrow_mindwire.github.client import GitHubClient
    from spirrow_mindwire.magickit.client import StreamableHttpChatroomMcp
    from spirrow_mindwire.magickit.read_only import ReadOnlyMcp

    from .phase2 import CLOSE_TOOLS
    from .scheduled import SCHEDULED_READ_TOOLS, run_scheduled_tick

    async def tick(
        inputs: ScheduledInputs,
        state: State,
        now: datetime,
        settings: Phase2Settings,
        report: Phase2Report,
    ) -> Phase2Report:
        inner = StreamableHttpChatroomMcp(url)
        reader = ReadOnlyMcp(inner, SCHEDULED_READ_TOOLS, label="scheduled sweep")
        closer = (
            ReadOnlyMcp(inner, CLOSE_TOOLS, label="scheduled sweep close")
            if settings.enabled
            else None
        )
        async with GitHubClient() as github:
            return await run_scheduled_tick(
                reader, closer, github, inputs, state, now, settings, report
            )

    return tick


def main(argv: list[str] | None = None, *, tick: Tick | None = None) -> int:
    args = build_parser().parse_args(argv)
    state_dir = Path(args.state_dir) if args.state_dir else default_state_dir()
    now = datetime.now(UTC)
    if args.command == "show":
        print("\n".join(digest_lines(state_dir, now)))
        return 0
    if args.command == "clear-latch":
        try:
            entry = clear_latch(state_dir, args.by, args.reason, now)
        except ValueError as exc:
            print(f"scheduled_cli: {exc}", file=sys.stderr)
            return 2
        except LockHeldError as exc:
            print(f"scheduled_cli: {exc}", file=sys.stderr)
            return 3
        except OSError as exc:
            print(f"scheduled_cli: clear-latch failed, latch still set: {exc}", file=sys.stderr)
            return 4
        print(json.dumps(entry, ensure_ascii=True, sort_keys=True))
        return 0
    try:
        config = load_sweep_config(Path(args.config))
        Phase2Settings(max_attempts=args.max_attempts, author=args.author, role=args.role)
        check_scheduled_cap(args.max_attempts)
    except (SweepConfigError, ValueError) as exc:
        print(f"scheduled_cli: {exc}", file=sys.stderr)
        return 2
    try:
        record, path = asyncio.run(
            run_once(
                tick or _live_tick(args.url),
                config,
                state_dir,
                requested_enable=bool(args.enable),
                max_attempts=args.max_attempts,
                author=args.author,
                role=args.role,
            )
        )
    except LockHeldError as exc:
        print(f"scheduled_cli: {exc}", file=sys.stderr)
        return 3
    record_path = None if path is None else str(path)
    print(json.dumps(record | {"record_path": record_path}, ensure_ascii=True, sort_keys=True))
    if record["persist_errors"]:
        print(f"scheduled_cli: {'; '.join(record['persist_errors'])}", file=sys.stderr)
        return 4
    if any(s.startswith("exception:") for s in record["stops"]):
        return 1
    return 3 if record["stopped"] else 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
