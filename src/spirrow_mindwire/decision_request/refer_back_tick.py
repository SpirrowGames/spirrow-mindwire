"""One refer-back tick per sweep: drive open reservations, repair recovery records (PR-C).

Thread T-decision-composer-prompt-v4-question-etiquette, PR-C rev.5 (msg-14333; go in
Einstein round 34) on top of rev.2-rev.4 (msg-14325, msg-14328, msg-14330).

:func:`run_tick` is the tick core. Its observation, post and tick-counter ports are
injected; PR-G supplies the real ones (the chatroom observer, the poster, ``body_ref``,
the tick counter and the lookup marker). Until then the ``-m`` entry point wires only
"off": given ``--prompt-version 5`` it refuses with ``NotWired`` before it opens or
creates anything (pinned by
``tests/test_refer_back_tick.py::test_cli_prompt_version_5_is_not_wired``).

One switch (rev.2 §1, rev.3 (a)): the tick is on only when the wrapper's prompt version
is exactly ``"5"``, the value that turns on the composer's refer-back path.

Off (rev.4): never creates the database file, never changes a reservation or recovery
row, never posts. When the file exists, :meth:`ReservationStore.connect` may initialise
the schema (pinned by
``tests/test_refer_back_tick.py::test_off_without_db_creates_no_file`` and
``tests/test_refer_back_tick.py::test_off_with_db_changes_nothing``).

On: one :func:`advance` per open reservation, then a repair pass over every terminal
reservation whose outcome carries a recovery (``unconfirmed``, and ``released`` with
``send_failed``): a missing record is written, unless the thread's head has moved off
the reservation's head; a key that was cleared is never written again (rev.2 §2,
Obj-30-1, Obj-31-2). The repair never posts and never changes a reservation.

The summary carries only ids, keys, states, result classes, exception class names and
counts (rev.2 §5) -- no post body, no exception message, no traceback.

Contract (ADR-2026-10-09-23 §2.2 / D15 as read by Bohr in msg-14307): the database is
Conductor-local state; a UNC path or a path on a ``DRIVE_REMOTE`` drive is refused
(rev.2 §4).
"""

from __future__ import annotations

import argparse
import functools
import json
import sys
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from spirrow_mindwire.decision_request.refer_back import (
    NON_TERMINAL,
    Observation,
    PostState,
    Reservation,
    outcome,
)
from spirrow_mindwire.decision_request.refer_back_store import (
    Advanced,
    Busy,
    RecoveryRecord,
    ReferPostError,
    ReservationStore,
    advance,
)

DB_FILENAME = "refer-back.sqlite3"
ON_PROMPT_VERSION = "5"
DRIVE_REMOTE = 4

Observe = Callable[[Reservation, int], Observation]
PostFor = Callable[[Reservation], None]
DriveType = Callable[[str], int]


class NetworkPathError(RuntimeError):
    """The store path is on a network share (UNC or a ``DRIVE_REMOTE`` drive)."""


class NotWired(RuntimeError):  # noqa: N818 -- the name rev.5 (iii) puts in the summary
    """The tick was asked to run on, but PR-G has not supplied its ports yet."""


class MissingKeyError(ValueError):
    """A reservation that needs a recovery record has no project or thread id."""


def _windows_drive_type(root: str) -> int:
    if sys.platform != "win32":
        return 0
    import ctypes

    return int(ctypes.windll.kernel32.GetDriveTypeW(root))


def refuse_network_path(path: Path, drive_type: DriveType = _windows_drive_type) -> None:
    """Raise :class:`NetworkPathError` for a UNC path or a ``DRIVE_REMOTE`` drive."""
    # resolve(strict=False) follows the links of the components that exist even when the
    # file itself is absent, so a local-looking alias of a share is checked at its target.
    text = str(path.resolve(strict=False))
    if any(t.startswith(("\\\\", "//")) for t in (str(path), text)):
        raise NetworkPathError("UNC path")
    drive = Path(text).drive
    if drive and drive_type(drive + "\\") == DRIVE_REMOTE:
        raise NetworkPathError("network drive")


@dataclass
class TickSummary:
    enabled: bool
    result: str = "ok"
    error_class: str | None = None
    counts: dict[str, int] = field(default_factory=dict)
    entries: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "result": self.result,
            "error_class": self.error_class,
            "counts": dict(sorted(self.counts.items())),
            "entries": self.entries,
        }


def _entry(
    res: Reservation,
    result: str,
    state: PostState | None = None,
    error: BaseException | None = None,
) -> dict[str, Any]:
    return {
        "reservation_id": res.reservation_id,
        "project": res.project,
        "thread_id": res.thread_id,
        "head_msg_id": res.origin_head,
        "state": (state or res.state).value,
        "result": result,
        "error_class": type(error).__name__ if error is not None else None,
    }


def _count(store: ReservationStore) -> dict[str, int]:
    counts: dict[str, int] = {}
    for res in store.list_by_state(PostState):
        counts[res.state.value] = counts.get(res.state.value, 0) + 1
    return counts


def run_tick(
    store: ReservationStore,
    enabled: bool,
    observe: Observe | None,
    post_for: PostFor | None,
    now_tick: int | None,
    *,
    drive_type: DriveType = _windows_drive_type,
) -> TickSummary:
    """Run one tick; see the module docstring for the on and off contracts."""
    path = Path(store.path)
    refuse_network_path(path, drive_type)
    summary = TickSummary(enabled=enabled)
    if not enabled:
        if path.exists():
            summary.counts = _count(store)
        return summary
    if observe is None or post_for is None or now_tick is None:
        raise NotWired("run_tick needs observe, post_for and now_tick when on")
    for res in store.list_by_state(NON_TERMINAL):
        try:
            obs = observe(res, now_tick)
            got = advance(store, res.reservation_id, obs, functools.partial(post_for, res))
        except ReferPostError as err:
            cause = err.__cause__ if err.__cause__ is not None else err
            summary.entries.append(_entry(res, "post_error", err.reservation.state, cause))
        except Exception as err:
            summary.entries.append(_entry(res, "error", error=err))
            summary.result = "error"
            summary.error_class = type(err).__name__
        else:
            if isinstance(got, Busy):
                summary.entries.append(_entry(res, "busy"))
            elif isinstance(got, Advanced):
                summary.entries.append(_entry(res, "advanced", got.reservation.state))
    terminal = [s for s in PostState if s not in NON_TERMINAL]
    settled = store.recovery_keys()
    for res in store.list_by_state(terminal):
        out = outcome(res)
        if out is None or out.recovery is None:
            continue
        # A key that already has a row (active or cleared) needs no repair, so it is not
        # observed again; ensure_recovery's INSERT OR IGNORE still guards a race.
        if (res.project, res.thread_id, res.origin_head) in settled:
            continue
        try:
            if res.project is None or res.thread_id is None:
                raise MissingKeyError(res.reservation_id)
            obs = observe(res, now_tick)
            if obs.head is not None and obs.head != res.origin_head:
                continue
            written = store.ensure_recovery(
                RecoveryRecord(
                    project=res.project,
                    thread_id=res.thread_id,
                    head_msg_id=res.origin_head,
                    recovery_class=out.recovery[0],
                    recovery_detail=out.recovery[1],
                )
            )
        except Exception as err:
            summary.entries.append(_entry(res, "error", error=err))
            summary.result = "error"
            summary.error_class = type(err).__name__
            continue
        # The key now has a row (written here or by another writer), so a later reservation
        # with the same key in this pass is not observed again.
        settled.add((res.project, res.thread_id, res.origin_head))
        if written:
            summary.entries.append(_entry(res, "restored"))
    summary.counts = _count(store)
    return summary


def main(
    argv: list[str] | None = None,
    *,
    drive_type: DriveType = _windows_drive_type,
    out: Any = None,
) -> int:
    """``python -m spirrow_mindwire.decision_request.refer_back_tick``.

    Prints one JSON summary line. Exit 0 = ok; 1 = the tick failed; 2 = ``NotWired``.
    """
    parser = argparse.ArgumentParser(prog="refer_back_tick")
    parser.add_argument("--state-dir", required=True)
    parser.add_argument("--prompt-version", default="3")
    parser.add_argument("--debug", action="store_true")
    args = parser.parse_args(argv)
    stream = out if out is not None else sys.stdout
    enabled = args.prompt_version == ON_PROMPT_VERSION
    summary = TickSummary(enabled=enabled)
    code = 0
    if enabled:
        summary.result = "error"
        summary.error_class = NotWired.__name__
        code = 2
    else:
        store = ReservationStore(Path(args.state_dir) / DB_FILENAME)
        try:
            summary = run_tick(store, False, None, None, None, drive_type=drive_type)
        except Exception as err:
            if args.debug:
                import traceback

                traceback.print_exc(file=sys.stderr)
            summary.result = "error"
            summary.error_class = type(err).__name__
            code = 1
    stream.write(json.dumps(summary.to_dict(), sort_keys=True) + "\n")
    return code


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
