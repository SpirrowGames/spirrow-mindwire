"""Mindwire operator CLI.

The former ``init-config`` command for the Tier-C rules file is gone
(T-tierc-rules-source-in-spirrow-docs, Bohr msg-11809 §5): the six articles are read from
spirrow-docs ``main``, so there is no local copy to place. The status / debug commands are
still deferred to a later phase.

``mindwire pr-diff-size --repo o/r --pr N [--head SHA]`` (T-fix-now-vs-followup-is-mechanical)
measures a PR's diff exactly as the naysayer gate does and prints ``decision=fix-now`` (exit 0)
or ``decision=split`` (exit 3); see :mod:`spirrow_mindwire.naysayer.pr_diff_size`.

``mindwire settled-close --dry-run [--include-legacy] [--projects a,b] [--format table]``
(T-done-disposition-auto-close boundary 6) lists, read-only, which open threads magickit's
settled-disposition carve-out would close; ``--tick`` is the sweep's call and does nothing unless
``sweep.json``'s ``settled_close.enabled`` is true. See :mod:`spirrow_mindwire.settled_close`.

``mindwire pr-ownership --pr o/r#N [--pr ...] --projects a,b`` (T-out-of-loop-develop-prs-have-no-
merger) prints, read-only, the evidence rows of every unresolved loop thread whose latest message
carries the PR (``confirmed`` / ``reviewing`` / ``handed_to_human`` with the relay's head) and an
``unread`` flag; see :mod:`spirrow_mindwire.pr_ownership`.

``mindwire clone-check --repo-dir <dir>`` (T-clone-guard-pin-ignored-only-in-mindwire, design
v2.1 D-3c, Bohr msg-6162 / msg-6164) re-judges a shared clone the sweep wrapper has parked after a
dirty-clone exit 8. It runs exactly what the dispatcher runs before a dispatch —
:func:`~spirrow_mindwire.pin_ignore.ensure_pin_ignored` then
:meth:`~spirrow_mindwire.clone_guard.CloneGuard.check` — and nothing else (no model session, no
MCP). Exit 0 = clean, prints nothing. Exit 8 = refused, prints the one
``MINDWIRE_DIRTY_CLONE_PAYLOAD <json>`` row through the same
:func:`~spirrow_mindwire.clone_guard.emit_dirty_clone_payload` the daemon uses. Exit 1 = the
clone's state could not be judged (any other exception): a one-line summary on stderr, no
traceback, so "could not tell" is never confused with "dirty".

``mindwire clone-recover --repo-dir <dir>`` (T-dirty-clone-wip-retreat-and-silent-stall-alerts,
PR-0) switches a ``wrong_head`` clone back to its default branch when every commit on its branch is
already on the remote; see :mod:`spirrow_mindwire.clone_recover`. Exit 0 recovered, 3 not
eligible (nothing changed), 1 failed. The wrapper calls it before ``clone-check``, which still
makes the release decision. ``--preserve --thread-id <id> --state-dir <dir>``
(T-role-exit-leaves-clone-off-default-branch PR-A) also switches back a clean clone whose commits
are not all on the remote, after keeping them on a local ``wip/`` ref, and records that ref for the
thread's next implementer turn.

``mindwire clone-retreat --repo-dir <dir> --thread-id <id> --head-msg <msg> --stop-reason <r>
--state-dir <dir>`` (same thread, PR-1a) runs after a launch: WIP to a ``wip/`` branch, or export a
patch to ``--state-dir`` and discard; see :mod:`spirrow_mindwire.clone_retreat`. Exit 0 clean /
retreated / discarded, 4 discard incomplete (still parked), 1 failed.

``mindwire slot-prep ...`` / ``mindwire slot-lease <action> ...`` (T-ephemeral-impl-clone-slot-per-
thread A2) borrow a pooled clone slot for one turn and move its lease; ``mindwire slot-finish ...``
(A3) hands it back at turn end after the save check; ``mindwire slot-recover ...`` (A4) runs that
turn end for a lease left held, by an operator; see :mod:`spirrow_mindwire.clone_slot_cli`. Called
by the sweep only when ``[loop].slots_root`` is set.

``mindwire continue-report [--days 7] [--config PATH]`` (T-implementer-self-continuation PR-2,
D-3) prints the weekly view of implementer self-continuations, read from the continuation ledger
(``<data_dir>/state/continuation_ledger.jsonl``) and nothing else: per thread, the admitted
continuations, the highest ``n``, the cap hits and the clone refusals. Exit 0.

``mindwire turn-eligible --project P --thread T --persona X`` (T-conductor-passes-thread-to-
session-tools) prints whether it is ``X``'s turn on ``T``, judged by the conductor's own head
resolution and roster; see :mod:`spirrow_mindwire.turn_eligible`. Exit 0 with the verdict JSON
(read ``eligible``, not the exit code), exit 1 when the thread could not be read.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Sequence
from pathlib import Path

from .config import load_settings


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="mindwire", description="Mindwire operator CLI.")
    sub = parser.add_subparsers(dest="command", required=True)
    size = sub.add_parser(
        "pr-diff-size",
        help="measure a PR's diff as the naysayer gate does; decide fix-now (exit 0) or split (3)",
    )
    size.add_argument("--repo", required=True, help="owner/repo")
    size.add_argument("--pr", required=True, type=int, help="pull request number")
    size.add_argument(
        "--head",
        default=None,
        help="head commit SHA to measure (default: local `git rev-parse HEAD`; must be pushed)",
    )
    band = sub.add_parser(
        "codex-band-count",
        help="count requests the Lexora ledger marks as in the codex prompt-limit band",
    )
    band.add_argument("--limit", type=int, default=100_000, help="newest ledger rows to read")
    check = sub.add_parser(
        "clone-check",
        help="re-judge a parked shared clone: exit 0 clean, 8 refused (payload row), 1 unknown",
    )
    check.add_argument("--repo-dir", required=True, type=Path, help="the shared clone to judge")
    recover = sub.add_parser(
        "clone-recover",
        help="switch a wrong_head clone back to its default branch if that loses no commit",
    )
    recover.add_argument("--repo-dir", required=True, type=Path, help="the shared clone")
    recover.add_argument(
        "--preserve",
        action="store_true",
        help="also recover unpushed commits / detached HEAD by keeping them on a local wip/ ref",
    )
    recover.add_argument("--thread-id", default=None, help="(--preserve) the thread to record for")
    recover.add_argument(
        "--state-dir", type=Path, default=None, help="(--preserve) where clone-retreats.jsonl is"
    )
    retreat = sub.add_parser(
        "clone-retreat",
        help="after a launch: move a dirty clone's WIP to a wip/ branch, or export and discard it",
    )
    retreat.add_argument("--repo-dir", required=True, type=Path, help="the shared clone")
    retreat.add_argument("--thread-id", required=True, help="the thread the launch ran")
    retreat.add_argument("--head-msg", default="-", help="the head msg the launch ran on")
    retreat.add_argument("--stop-reason", default="-", help="how the launch ended")
    retreat.add_argument(
        "--state-dir", required=True, type=Path, help="where discard patches are written"
    )
    retreat.add_argument(
        "--slot-mode",
        action="store_true",
        help="[loop].slots_root is set: never discard; leave the WIP for the turn-pre procedure",
    )
    from .clone_slot_cli import add_parsers as add_slot_parsers

    add_slot_parsers(sub)
    from .session_board_recover import add_parser as add_board_recover_parser

    add_board_recover_parser(sub)
    from .session_board_audit import add_parser as add_board_audit_parser

    add_board_audit_parser(sub)
    from .hooks.install import add_parser as add_hooks_parser

    add_hooks_parser(sub)
    # T-discretion-precedents-inject-into-role-turns, PR #679 ruling condition 1.
    ph = sub.add_parser(
        "precedents-health",
        help="report a run of precedent snapshot failures as an operator notice",
    )
    ph.add_argument("--state-dir", required=True, type=Path, help="<data_dir>/state")
    # T-secretary-guard-carveout PR-5b 2b (Bohr msg-14665 / msg-14667, Einstein round 38).
    shadow = sub.add_parser(
        "secretary-shadow", help="stage-S secretary shadow: offline evaluation of R-stop rows"
    )
    shadow_sub = shadow.add_subparsers(dest="shadow_command", required=True)
    shadow_eval = shadow_sub.add_parser(
        "eval", help="evaluate R-stop rows and append the results to secretary_shadow.jsonl"
    )
    shadow_eval.add_argument("--state-dir", required=True, type=Path, help="<data_dir>/state")
    cont = sub.add_parser(
        "continue-report",
        help="weekly view of implementer self-continuations, from the continuation ledger",
    )
    cont.add_argument("--days", type=int, default=7, help="window length in days (default 7)")
    cont.add_argument(
        "--config",
        type=Path,
        default=None,
        help="mindwire.toml to resolve the ledger path from (default: the standard location)",
    )
    settled = sub.add_parser(
        "settled-close",
        help="settled_close: --dry-run lists what would close (read only); --tick is the sweep's",
    )
    from .settled_close.__main__ import add_arguments as add_settled_close_arguments

    add_settled_close_arguments(settled)
    own = sub.add_parser(
        "pr-ownership",
        help="which unresolved loop threads carry a PR on their latest message (read only, JSON)",
    )
    from .pr_ownership import add_arguments as add_pr_ownership_arguments

    add_pr_ownership_arguments(own)
    push = sub.add_parser(
        "ownership-push",
        help="push PR-ownership records to magickit (snapshot or single PUTs; --dry-run measures)",
    )
    from .ownership_push import add_arguments as add_ownership_push_arguments

    add_ownership_push_arguments(push)
    drift = sub.add_parser(
        "ledger-drift",
        help="ledger_drift: where the task ledger lags merged PRs / open threads (read only)",
    )
    from .ledger_drift.__main__ import add_arguments as add_ledger_drift_arguments

    add_ledger_drift_arguments(drift)
    iso = sub.add_parser(
        "turn-isolation-check",
        help="S8: check the turn user's credentials and clones; exit 0 ok/off, 10 stop",
    )
    iso.add_argument(
        "--clone", action="append", default=[], type=Path, help="a clone to probe (repeatable)"
    )
    iso.add_argument(
        "--config",
        type=Path,
        default=None,
        help="mindwire.toml to read [turn.isolation] from (default: the standard location)",
    )
    te = sub.add_parser(
        "turn-eligible",
        help="is it <persona>'s turn on a thread, as the conductor judges? JSON; exit 1 = no read",
    )
    from .turn_eligible import add_arguments as add_turn_eligible_arguments

    add_turn_eligible_arguments(te)
    xt = sub.add_parser(
        "executor-tick",
        help="ADR-23 unit 4b: one executor tick (report-only in this build); no-op if unconfigured",
    )
    from .executor_pool.executor_tick_cli import add_arguments as add_executor_tick_arguments

    add_executor_tick_arguments(xt)
    xr = sub.add_parser(
        "executor-recover",
        help="ADR-23 4c-3b: exit 10 + stop-reason= line if a run may be in flight; no-op if off",
    )
    from .executor_pool.executor_recover_cli import add_arguments as add_executor_recover_arguments

    add_executor_recover_arguments(xr)
    return parser


def clone_check(repo_dir: Path) -> int:
    """``mindwire clone-check``: ensure → guard, mapped to exit 0 / 8 / 1 (see module docstring)."""
    from .clone_guard import (
        DIRTY_CLONE_EXIT_CODE,
        CloneGuard,
        DirtyCloneError,
        emit_dirty_clone_payload,
    )
    from .pin_ignore import ensure_pin_ignored

    try:
        ensure_pin_ignored(repo_dir)
        CloneGuard(repo_dir).check()
    except DirtyCloneError as exc:
        emit_dirty_clone_payload(exc)
        return DIRTY_CLONE_EXIT_CODE
    except Exception as exc:
        summary = " ".join(str(exc).split()) or "-"
        name = type(exc).__name__
        print(f"clone-check: cannot judge {repo_dir}: {name}: {summary}", file=sys.stderr)
        return 1
    return 0


def main(argv: Sequence[str] | None = None) -> None:
    """Entry point for the `mindwire` operator CLI."""
    args = _build_parser().parse_args(argv)
    if args.command == "pr-diff-size":
        from .naysayer.pr_diff_size import run

        raise SystemExit(run(args.repo, args.pr, args.head))
    if args.command == "codex-band-count":
        from .naysayer.codex_band_count import run as run_band_count

        raise SystemExit(run_band_count(args.limit))
    if args.command == "clone-check":
        raise SystemExit(clone_check(args.repo_dir))
    if args.command == "settled-close":
        from .settled_close.__main__ import run as run_settled_close

        raise SystemExit(run_settled_close(args))
    if args.command == "pr-ownership":
        from .pr_ownership import run as run_pr_ownership

        raise SystemExit(run_pr_ownership(args))
    if args.command == "ownership-push":
        from .ownership_push import run as run_ownership_push

        raise SystemExit(run_ownership_push(args))
    if args.command == "ledger-drift":
        from .ledger_drift.__main__ import run as run_ledger_drift

        raise SystemExit(run_ledger_drift(args))
    if args.command == "clone-recover":
        from .clone_recover import run as run_clone_recover

        if args.preserve and (not args.thread_id or args.state_dir is None):
            print("clone-recover: --preserve needs --thread-id and --state-dir", file=sys.stderr)
            raise SystemExit(2)
        raise SystemExit(
            run_clone_recover(
                args.repo_dir,
                preserve=args.preserve,
                thread_id=args.thread_id,
                state_dir=args.state_dir,
            )
        )
    if args.command == "clone-retreat":
        from .clone_retreat import run as run_clone_retreat

        raise SystemExit(
            run_clone_retreat(
                args.repo_dir,
                thread_id=args.thread_id,
                head_msg=args.head_msg,
                stop_reason=args.stop_reason,
                state_dir=args.state_dir,
                slot_mode=args.slot_mode,
            )
        )
    if args.command in ("slot-prep", "slot-lease", "slot-finish", "slot-recover", "quarantine-gc"):
        from .clone_slot_cli import run_finish, run_gc, run_lease, run_prep, run_recover

        runner = {
            "slot-prep": run_prep,
            "slot-lease": run_lease,
            "slot-finish": run_finish,
            "slot-recover": run_recover,
            "quarantine-gc": run_gc,
        }
        raise SystemExit(runner[args.command](args))
    if args.command == "precedents-health":
        from .precedents import snapshot_failure_health

        # Prints ``MINDWIRE_PRECEDENTS_HEALTH <json>`` (ASCII) for the sweep wrapper, which sends
        # each notice to the operator. A read failure is exit 1: the wrapper logs it and goes on.
        try:
            report = snapshot_failure_health(args.state_dir)
        except Exception as exc:
            print(f"precedents-health failed: {type(exc).__name__}: {exc}", file=sys.stderr)
            raise SystemExit(1) from exc
        print("MINDWIRE_PRECEDENTS_HEALTH " + json.dumps(report, sort_keys=True))
        raise SystemExit(0)
    if args.command == "session-board-audit":
        from .session_board_audit import run as run_board_audit

        raise SystemExit(run_board_audit(args))
    if args.command == "session-board-recover":
        from .session_board_recover import run as run_board_recover

        raise SystemExit(run_board_recover(args))
    if args.command == "hooks":
        from .hooks.install import run as run_hooks

        raise SystemExit(run_hooks(args))
    if args.command == "secretary-shadow":
        import json as _json

        from .secretary_shadow.aggregate import run_eval

        print(_json.dumps(run_eval(args.state_dir), ensure_ascii=False, sort_keys=True))
        raise SystemExit(0)
    if args.command == "continue-report":
        from .conductor.continuation_ledger import report_text
        from .config import resolve_continuation_ledger_path

        if args.days < 1:
            print("continue-report: --days must be >= 1", file=sys.stderr)
            raise SystemExit(2)
        path = resolve_continuation_ledger_path(load_settings(args.config))
        print(report_text(path, days=args.days))
        raise SystemExit(0)
    if args.command == "turn-isolation-check":
        from .turn_isolation.check import run as run_isolation_check

        user = load_settings(args.config).turn.isolation.user
        raise SystemExit(run_isolation_check(user, args.clone))
    if args.command == "turn-eligible":
        from .turn_eligible import run as run_turn_eligible

        raise SystemExit(run_turn_eligible(args))
    if args.command == "executor-tick":
        from .executor_pool.executor_tick_cli import run as run_executor_tick

        raise SystemExit(run_executor_tick(args))
    if args.command == "executor-recover":
        from .executor_pool.executor_recover_cli import run as run_executor_recover

        raise SystemExit(run_executor_recover(args))
    raise SystemExit(2)  # unreachable: argparse rejects anything else


if __name__ == "__main__":  # the sweep wrapper runs `python -m spirrow_mindwire.cli clone-check`
    main()
