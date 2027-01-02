"""D-16ab stall-ledger tick CLI -- log-only evaluation of stalled units.

Spec: T-stalled-pr-has-no-detector msg-4685 §1 (``--data-dir``), msg-4697 §2 /
msg-4699 §2 (``--list-quarantined`` / ``--clear-quarantined``).

Four modes::

    # one heartbeat (scheduled by deploy/run-stall-ledger-tick.ps1, D-16c)
    uv run python scripts/stall_ledger_tick.py --data-dir ~/spirrow-mindwire-data \\
        --repo SpirrowGames/spirrow-mindwire --project spirrow-mindwire

    # show quarantined ledger records, pending clear requests and the last lock holder
    uv run python scripts/stall_ledger_tick.py --data-dir ... --list-quarantined

    # D-16d-1: head groups, pending heads, NEXT: human threads and open records, read from
    # the store only (no chatroom / GitHub call, no lock, no write)
    uv run python scripts/stall_ledger_tick.py --data-dir ... --report

    # ask the next tick to clear one quarantined ledger record
    uv run python scripts/stall_ledger_tick.py --data-dir ... \\
        --clear-quarantined pr:SpirrowGames/spirrow-mindwire#206

The store path is always ``<data-dir>/state/stall-ledger.json``; nothing in Python
hard-codes it.

**Single writer.** Only a tick holding the OS lock on ``stall-ledger.lock`` writes the
store. ``--clear-quarantined`` never touches the store: it drops a request file that the
next tick applies (msg-4699 §2). ``--list-quarantined`` and ``--report`` only read.

**What this never touches.** It writes nothing to the digest, Discord, the chatroom or
GitHub (msg-4685 §8). It reads ``quarantine.json`` and never writes it, and it never
reads ``sweep.json``. Chatroom access goes through ``ReadOnlyMcp`` with a two-tool read
allowlist.

Output: JSON lines on stdout, ASCII-only (the repo's D-33 rule for machine-read stdout).
Exit code 0 whenever a heartbeat line was written -- including ``evaluated=false`` --
because the line itself carries the verdict; 2 on a usage error.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import json
import os
import socket
import sys
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.config import DEFAULT_DATA_DIR
from spirrow_mindwire.magickit.read_only import ReadOnlyMcp
from spirrow_mindwire.stall_ledger import board, resolutions, unwoken
from spirrow_mindwire.stall_ledger.adapters import (
    DEFAULT_FETCH_TIMEOUT,
    Adapter,
    ChatroomThreadAdapter,
    GitHubOpenPrAdapter,
    ProjectControl,
    QuarantineFileAdapter,
    github_credential_present,
    read_project_control,
)
from spirrow_mindwire.stall_ledger.conductor_source import ConductorTickAdapter
from spirrow_mindwire.stall_ledger.driver import DEFAULT_T_TICK_MAX, TickPaths, run_tick
from spirrow_mindwire.stall_ledger.lock import LedgerLock, read_payload
from spirrow_mindwire.stall_ledger.notify import (
    ENV_MODE,
    Mode,
    NoticeState,
    mode_from_env,
    notice_state_filename,
    open_stops,
    run_notify,
)
from spirrow_mindwire.stall_ledger.reasons import load_state_files
from spirrow_mindwire.stall_ledger.report import report_from_path
from spirrow_mindwire.stall_ledger.scope import LoopScope, load_scope
from spirrow_mindwire.stall_ledger.standing import (
    clone_stops,
    early_thread_stops,
    hold_is_due,
    hold_stops,
    merge_early,
    parked_sync_failures,
    spawn_refused_stops,
    sweep_deferral_stops,
    unwoken_stops,
)
from spirrow_mindwire.stall_ledger.store import (
    load_store_readonly,
    read_clear_requests,
    write_clear_request,
)
from spirrow_mindwire.stall_ledger.timing import check_timing


def _parse_repo(text: str) -> tuple[str, str]:
    owner, sep, repo = text.partition("/")
    if not sep or not owner or not repo or "/" in repo:
        raise argparse.ArgumentTypeError(f"--repo expects owner/name, got {text!r}")
    return owner, repo


def _print(obj: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")


def list_quarantined(paths: TickPaths) -> int:
    """Read-only: quarantine entries, pending requests, and the last lock holder."""
    entries, detail = load_store_readonly(paths.store)
    requests, invalid = read_clear_requests(paths.requests)
    _print(
        {
            "kind": "quarantined_list",
            "store": detail,
            "quarantined_records": entries,
            "pending_clear_requests": [
                {
                    "unit_key": r.unit_key,
                    "requested_by": r.requested_by,
                    "requested_at": r.requested_at,
                    "file": r.path.name,
                }
                for r in requests
            ],
            "invalid_clear_requests": [{"file": b.path.name, "detail": b.detail} for b in invalid],
            "lock_last_holder": read_payload(paths.lock),
        }
    )
    return 0


def report(paths: TickPaths) -> int:
    """Read-only: the head cache and open records (``stall_ledger.report``). Fetches nothing."""
    _print(report_from_path(paths.store))
    return 0


def clear_quarantined(paths: TickPaths, unit_key: str, requested_by: str) -> int:
    target = write_clear_request(paths.requests, unit_key, requested_by, datetime.now(UTC))
    _print(
        {
            "kind": "clear_requested",
            "key": unit_key,
            "requested_by": requested_by,
            "request_file": target.name,
            "note": "applied by the next tick; see --list-quarantined",
        }
    )
    return 0


def _failing_sources(lines: list[dict[str, Any]], scope: LoopScope | None) -> dict[str, str]:
    """Sources this tick could not read, by name -> outcome (the notifier's "blind" input)."""
    failing: dict[str, str] = {}
    beats = [line for line in lines if line.get("kind") == "heartbeat"]
    if beats:
        beat = beats[-1]
        for source in beat.get("sources") or []:
            if not isinstance(source, dict):
                continue
            name = str(source.get("name"))
            if source.get("fetch_outcome") != "ok":
                failing[name] = str(source.get("fetch_outcome"))
            elif isinstance(source.get("unrecognized"), int) and source["unrecognized"] > 0:
                # Listed, but some units could not be read: their records are frozen, so a stop
                # among them goes unseen. One tick of this is normal (GitHub computes merge state
                # lazily); an hour of it is a blind spot (2026-11-30 07:42: 5 of 5 PRs unread).
                failing[name] = (
                    f"partial: {source['unrecognized']} of {source.get('examined')} unreadable"
                )
        if beat.get("evaluated") is False:
            failing["stall-ledger"] = str(
                beat.get("tick_aborted") or beat.get("tick_skipped") or "not evaluated"
            )
    if scope is not None:
        for i, problem in enumerate(scope.problems):
            failing[f"scope#{i}"] = problem
    return failing


async def _tick(args: argparse.Namespace, paths: TickPaths) -> int:
    fetch_timeout = timedelta(seconds=args.fetch_timeout_seconds)
    adapters: list[Adapter] = []
    controls: dict[str, ProjectControl | None] = {}
    github = None
    mcp = None
    scope: LoopScope | None = None
    if args.sweep_json is not None:
        # T-unified-stop-watchdog: every project and repository the loop serves, not just the
        # ones named on the command line (the scheduled task names spirrow-mindwire only).
        scope = load_scope(args.sweep_json)
        for problem in scope.problems:
            print(f"stall_ledger_tick: scope: {problem}", file=sys.stderr)
        for repo in scope.repos:
            if repo not in args.repo:
                args.repo.append(repo)
        for project in scope.projects:
            if project not in args.project:
                args.project.append(project)
    if args.repo:
        from spirrow_mindwire.github.client import GitHubClient, github_token

        # msg-6415 Q2: decide "is there a credential" here, at the tick's entry, and make a
        # missing one loud -- the github source then fails as ``auth_missing`` without a
        # single request instead of running unauthenticated into the per-IP rate limit.
        credential_present = github_credential_present(github_token())
        if not credential_present:
            print(
                "stall_ledger_tick: no GitHub token (MINDWIRE_GITHUB_TOKEN / GITHUB_TOKEN unset "
                "or blank); github sources report auth_missing and make no request. The "
                "scheduled wrapper passes MINDWIRE_STALL_LEDGER_GITHUB_TOKEN through "
                "(docs/deploy.md, Stall ledger tick).",
                file=sys.stderr,
            )
        github = GitHubClient(timeout_seconds=args.fetch_timeout_seconds)
        for owner, repo in args.repo:
            adapters.append(
                GitHubOpenPrAdapter(
                    github,
                    owner,
                    repo,
                    fetch_timeout=fetch_timeout,
                    credential_present=credential_present,
                )
            )
    if args.project:
        from spirrow_mindwire.magickit.client import StreamableHttpChatroomMcp

        mcp = StreamableHttpChatroomMcp(args.url)
        for project in args.project:
            control = await read_project_control(mcp, project, fetch_timeout=fetch_timeout)
            controls[project] = control
            adapters.append(
                ChatroomThreadAdapter(mcp, project, fetch_timeout=fetch_timeout, control=control)
            )
    adapters.append(QuarantineFileAdapter(paths.quarantine_json))
    if args.conductor_log_dir is not None:
        adapters.append(
            ConductorTickAdapter(
                args.conductor_log_dir,
                args.host or socket.gethostname().lower(),
                planned_stop_markers=tuple(args.planned_stop_marker),
            )
        )
    try:
        outcome = await run_tick(
            paths=paths,
            adapters=adapters,
            t_tick_max=timedelta(seconds=args.t_tick_max_seconds),
            fetch_timeout=fetch_timeout,
        )
        await _refresh_unwoken(paths, scope, controls, mcp, github, fetch_timeout)
    finally:
        if github is not None:
            await github.aclose()
    _notify(args, paths, getattr(outcome, "lines", []), scope, controls)
    return 0


async def _refresh_unwoken(
    paths: TickPaths,
    scope: LoopScope | None,
    controls: Mapping[str, ProjectControl | None],
    mcp: Any,
    github: Any,
    fetch_timeout: timedelta,
) -> None:
    """A-2: read the conditions of the declared waits in the head cache (:mod:`~.unwoken`).

    Under the ledger lock, like every other write of the ledger's state. A failure is logged and
    costs this tick's reads only: the rows stay as the last tick left them.
    """
    now = datetime.now(UTC)
    lock = LedgerLock(paths.lock)
    if not lock.acquire({"pid": os.getpid(), "started_at": now.isoformat(), "phase": "unwoken"}):
        _print({"at": now.isoformat(), "kind": "unwoken_skipped", "reason": "locked"})
        return
    try:
        try:
            raw = json.loads(paths.store.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        heads = raw.get("thread_heads") if isinstance(raw, dict) else None
        if not isinstance(heads, dict):
            return  # an unreadable store: keep the rows as they are
        reader = (
            ReadOnlyMcp(mcp, unwoken.FACT_READ_TOOLS, label="stall ledger (unwoken)")
            if mcp is not None
            else None
        )
        rows = await unwoken.refresh(
            paths.state_dir,
            heads,
            scope=scope if scope is not None else LoopScope((), ()),
            held={p for p, c in controls.items() if c is not None and c.held},
            mcp=reader,
            gh=github,
            timeout=fetch_timeout,
            now=now,
        )
        _print({"at": now.isoformat(), "kind": "unwoken", "held": len(rows)})
    except Exception as exc:  # never costs the tick or its notices
        print(f"stall_ledger_tick: unwoken: {exc!r}", file=sys.stderr)
    finally:
        lock.release({"released_at": datetime.now(UTC).isoformat()})


def _since(entry: object, now: datetime) -> datetime:
    """``failing_since`` of a source in the notice state, else ``now``."""
    if isinstance(entry, dict) and isinstance(entry.get("failing_since"), str):
        try:
            return datetime.fromisoformat(entry["failing_since"].replace("Z", "+00:00"))
        except ValueError:
            pass
    return now


def _notify(
    args: argparse.Namespace,
    paths: TickPaths,
    lines: list[dict[str, Any]],
    scope: LoopScope | None,
    controls: Mapping[str, ProjectControl | None] | None = None,
) -> None:
    """The notify pass, under the ledger lock (the notice state has one writer)."""
    mode = Mode(args.notify) if args.notify else mode_from_env(os.environ.get(ENV_MODE))
    if mode is Mode.OFF:
        return
    now = datetime.now(UTC)
    lock = LedgerLock(paths.lock)
    if not lock.acquire({"pid": os.getpid(), "started_at": now.isoformat(), "phase": "notify"}):
        _print({"at": now.isoformat(), "kind": "notify_skipped", "reason": "locked"})
        return
    try:
        try:
            raw = json.loads(paths.store.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            raw = None
        envelope: dict[str, Any] = raw if isinstance(raw, dict) else {}
        files = load_state_files(paths.state_dir)
        loop_scope = scope if scope is not None else LoopScope((), ())
        failing = _failing_sources(lines, scope)
        failing.update(parked_sync_failures(paths.state_dir))
        # The board first: a board that cannot be reached is a blind source like any other, and
        # the notices below then say so (T-unified-stop-watchdog, Takahito 2026-11-30).
        # PR-2b: a thread the sweep's own state explains is a stop from the first tick, in place
        # of the ledger's stop of that thread (one stop per thread).
        heads = envelope.get("thread_heads")
        head_map = heads if isinstance(heads, dict) else {}
        early = early_thread_stops(files, head_map, scope=loop_scope, now=now)
        # A-2: a wait whose condition holds but nobody woke. A thread the sweep's state already
        # explains keeps that stop (one stop per thread).
        early_units = {s.unit for s in early}
        early += [
            s
            for s in unwoken_stops(unwoken.load_state(paths.state_dir), head_map, now=now)
            if s.unit not in early_units
        ]
        ledger_stops = merge_early(
            open_stops(envelope, files=files, scope=loop_scope, now=now), early
        ) + sweep_deferral_stops(files, now=now)
        clones = clone_stops(files, now=now)
        holds = hold_stops(controls or {}, now=now)
        # The board shows every hold with its age; Discord hears of one past HOLD_NOTIFY_AFTER.
        # One per cause, already past its hour (the sweep defers such launches, never quarantines).
        refused = spawn_refused_stops(
            files, now=now, open_units=resolutions.open_units(paths.state_dir)
        )
        stops = ledger_stops + clones + holds + refused
        notify_stops = (
            ledger_stops + clones + [h for h in holds if hold_is_due(h, now=now)] + refused
        )
        known = NoticeState.load(paths.state_dir / notice_state_filename(mode)).sources
        blind = {name: (outcome, _since(known.get(name), now)) for name, outcome in failing.items()}
        result = board.push(
            base_url=os.environ.get(board.ENV_BASE_URL),
            host=args.host or socket.gethostname().lower(),
            stops=stops,
            blind=blind,
            now=now,
            # PR-B: the board folds a wait under the row it waits on (display only).
            heads=head_map,
        )
        _print(
            {"at": now.isoformat(), "kind": "board_put", "ok": result.ok, "detail": result.detail}
        )
        if not result.ok:
            failing["board"] = result.detail
        resolved_by: dict[str, str] = {}
        # An unreadable store would make every ledger stop look cleared: log nothing then.
        if isinstance(raw, dict):
            carry = {f"hold:{p}" for p, c in (controls or {}).items() if c is None}
            clone_reasons = {
                f"clone:{key}": str(entry.get("reason"))
                for key, entry in files.dirty_clones.items()
                if isinstance(entry, dict)
            }
            for item in resolutions.track(
                paths.state_dir,
                stops,
                lines=lines,
                now=now,
                carry=carry,
                clone_reasons=clone_reasons,
            ):
                _print({"at": now.isoformat(), **item.to_json()})
                resolved_by[item.notice_id] = resolutions.LABEL[item.resolved_by]
        run_notify(
            mode=mode,
            state_dir=paths.state_dir,
            envelope=envelope,
            failing_sources=failing,
            files=files,
            scope=loop_scope,
            now=now,
            log=lambda line: _print({"at": now.isoformat(), **line}),
            stops=notify_stops,
            resolved_by=resolved_by,
        )
    finally:
        lock.release({"released_at": datetime.now(UTC).isoformat()})


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--data-dir",
        type=Path,
        default=DEFAULT_DATA_DIR,
        help=f"data root; store = <data-dir>/state/stall-ledger.json (default: {DEFAULT_DATA_DIR})",
    )
    parser.add_argument("--repo", action="append", type=_parse_repo, default=[])
    parser.add_argument("--project", action="append", default=[])
    parser.add_argument("--url", default=None, help="magickit MCP URL (default: env/in-code)")
    parser.add_argument(
        "--sweep-json",
        type=Path,
        default=None,
        help="watch every project / repository of this sweep.json too (T-unified-stop-watchdog)",
    )
    parser.add_argument(
        "--conductor-log-dir",
        type=Path,
        default=None,
        help="watch the conductor's last finished tick in conductor-<date>.log under this dir",
    )
    parser.add_argument("--host", default=None, help="name of the conductor unit (default: host)")
    parser.add_argument(
        "--planned-stop-marker",
        action="append",
        type=Path,
        default=[],
        help="a file whose fresh presence declares a planned conductor stop (weekly reboot)",
    )
    parser.add_argument(
        "--notify",
        choices=[m.value for m in Mode],
        default=None,
        help=f"stop notices: off / shadow / on (default: env {ENV_MODE}, else shadow)",
    )
    parser.add_argument(
        "--t-tick-max-seconds",
        type=float,
        default=DEFAULT_T_TICK_MAX.total_seconds(),
        help="whole-tick deadline (default: stall_ledger.timing.T_TICK_MAX)",
    )
    parser.add_argument(
        "--fetch-timeout-seconds",
        type=float,
        default=DEFAULT_FETCH_TIMEOUT.total_seconds(),
        help="per-fetch timeout (default: stall_ledger.timing.FETCH_TIMEOUT)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--list-quarantined", action="store_true")
    mode.add_argument("--clear-quarantined", metavar="UNIT_KEY")
    mode.add_argument("--report", action="store_true")
    parser.add_argument("--requested-by", default=None)
    args = parser.parse_args(argv)
    # An override that leaves no room for one head read would leave unread thread heads
    # unread forever (msg-5747 advisory); refuse it rather than run a tick that can't
    # make progress.
    problem = check_timing(
        t_tick_max=timedelta(seconds=args.t_tick_max_seconds),
        fetch_timeout=timedelta(seconds=args.fetch_timeout_seconds),
    )
    if problem is not None:
        parser.error(problem)

    paths = TickPaths(state_dir=args.data_dir / "state")
    if args.list_quarantined:
        return list_quarantined(paths)
    if args.report:
        return report(paths)
    if args.clear_quarantined:
        requested_by = args.requested_by or getpass.getuser()
        return clear_quarantined(paths, args.clear_quarantined, requested_by)
    return asyncio.run(_tick(args, paths))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
