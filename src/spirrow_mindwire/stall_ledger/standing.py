"""Stops the ledger does not age: they are read whole from the loop's own state every tick.

T-unified-stop-watchdog, design answers B-1..B-3 (2026-12-01):

* **B-2, one tick for whole-repository stops.** A dirty shared clone stops every role of that
  repository at once. The per-cause alert it replaces fired as soon as the clone was parked; the
  ledger's per-thread thresholds (6h) would make that hours later. A parked clone is therefore a
  stop of its own, with no threshold: the first tick that reads ``dirty-clones.json`` reports it.
  (Quarantine entries already open with ``N = 0``; the conductor unit is the host-wide one.)
* **B-3, a forgotten hold.** A held project's threads are not stops (a hold is a human's declared
  stop), so a hold nobody lifts would hide every thread of the project forever. Every hold goes on
  the board with its age; one older than :data:`HOLD_NOTIFY_AFTER` is also notified.
* **B-1, the human parks must stay visible.** A thread the machine handed to a human (a conductor
  notice ending ``NEXT: human``) is not a stop: it reaches the board through the parked index
  (``deploy/lib/BoardParkedSync.ps1``). A project whose parked index is not reaching the board is
  therefore a blind source here, so it is noticed by the same path as any other unread input.
* **PR-2b, the sweep's own reasons, at once** (Takahito 2026-12-04). A thread the sweep keeps not
  launching for a machine cause, or one the conductor parked on a machine cause, used to show here
  only past the per-thread threshold (6h), often as 理由不明, while the wrapper notified it at once.
  The sweep now writes what it holds back to ``launch-deferred.json``, and head_skip already holds
  the machine-caused park; both open a thread stop from the first tick that reads them
  (:func:`early_thread_stops`), and a cause that holds the whole sweep back is a stop of its own
  (:func:`sweep_deferral_stops`). The early stop takes the thread's unit, so a thread is one stop:
  :func:`merge_early` keeps it in place of the ledger's own stop of that thread.
* **A-2, a wait whose condition holds but nobody woke** (Takahito 2026-12-01): a ``BLOCKED-ON``
  head is not a stop until its 72h ceiling. When its condition has held for an hour and the head
  is still the waiting message, the park-wake tick has failed to end it; :func:`unwoken_stops`
  makes that a thread stop (:mod:`~.unwoken`), merged like the early stops above.
"""

from __future__ import annotations

import json
from collections.abc import Collection, Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.stall_ledger.adapters import ProjectControl
from spirrow_mindwire.stall_ledger.notify import OpenStop
from spirrow_mindwire.stall_ledger.playbook import PLAYBOOK, detail_words, one
from spirrow_mindwire.stall_ledger.reasons import (
    StateFiles,
    deferral_applies,
    deferred_finding,
    explain_thread,
)
from spirrow_mindwire.stall_ledger.scope import LoopScope
from spirrow_mindwire.stall_ledger.unwoken import UNWOKEN_AFTER

#: A hold older than this is notified (the board shows every hold from the start).
HOLD_NOTIFY_AFTER = timedelta(days=3)
#: A hold is often deliberate (a manual lane drives the project; spirrow-voxelworld has been held
#: since 2026-11-22 for that). After the first notice it is repeated weekly, not daily.
HOLD_REMIND_EVERY = timedelta(days=7)

PARKED_SYNC_FILE = "board-parked-sync.json"

#: Spawns refused before start are retried by the sweep (5, 10, then every 15 min); one that has
#: kept being refused this long is a cause worth one notice (Takahito 2026-12-02: "1h 続いたら").
SPAWN_REFUSED_NOTIFY_AFTER = timedelta(hours=1)
#: Threads named in the one notice; the rest are counted.
_SPAWN_REFUSED_LIST = 10


def _parse(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def clone_stops(files: StateFiles, *, now: datetime) -> list[OpenStop]:
    """One stop per parked shared clone (``dirty-clones.json``), from the first tick."""
    out: list[OpenStop] = []
    for key, entry in files.dirty_clones.items():
        if not isinstance(entry, dict):
            continue
        parsed = _parse(entry.get("since"))
        since = parsed or now
        id_since = parsed.isoformat() if parsed else entry.get("since") or ""
        detail = entry.get("detail")
        diagnosis = one(
            "clone_dirty",
            why=detail_words(entry.get("reason")),
            detail=f": {detail}" if detail else "",
            where=entry.get("repo_dir") or key,
        )
        out.append(
            OpenStop(
                # The parsed instant when there is one: the same ``since`` written in another
                # form (the wrapper re-saves the row every tick) must stay the same stop. An
                # unreadable one keeps its raw text, so the id does not move with ``now``.
                notice_id=f"clone:{key}@{id_since}",
                unit=f"clone:{key}",
                since=since,
                next_token=None,
                reason=diagnosis.reason,
                next_action=diagnosis.next_action,
                next_who=diagnosis.next_who,
                causes=diagnosis.causes,
            )
        )
    return out


def hold_stops(controls: Mapping[str, ProjectControl | None], *, now: datetime) -> list[OpenStop]:
    """Every held project, with how long it has been held. The caller decides what to notify."""
    out: list[OpenStop] = []
    for project, control in sorted(controls.items()):
        if control is None or not control.held:
            continue
        since = control.held_since or now
        stamp = control.held_since.isoformat() if control.held_since else ""
        diagnosis = one("hold", project=project, notify_after=HOLD_NOTIFY_AFTER.days)
        out.append(
            OpenStop(
                notice_id=f"hold:{project}@{stamp}",
                unit=f"hold:{project}",
                since=since,
                next_token=None,
                reason=diagnosis.reason,
                remind_every=HOLD_REMIND_EVERY,
                next_action=diagnosis.next_action,
                next_who=diagnosis.next_who,
                causes=diagnosis.causes,
            )
        )
    return out


def spawn_refused_stops(
    files: StateFiles, *, now: datetime, open_units: Collection[str] = ()
) -> list[OpenStop]:
    """One stop per role whose spawns have been refused before start for an hour or more.

    T-naysayer-attestation-preflight-counts-toward-stall (Takahito 2026-12-02): such a refusal is
    a launch deferral, not a quarantine, so nothing per thread is notified. When a cause persists
    (the naysayer backend down), the watchdog says so once, with the threads it holds up; the
    stop's unit is the cause, so its end is one recovery notice. The thread stops themselves are
    explained by the ``spawn_refused_thread`` reason.

    The hour is a threshold for *opening* the stop only. ``open_units`` are the units open at the
    last tick: a cause already open stays open while any refusal of it remains, however recent
    (PR #626 gate round 2, objection 1 -- otherwise the oldest thread recovering while a younger
    one is still refused would read as a recovery, and the continuing outage would be announced
    again an hour later).
    """
    groups: dict[str, list[tuple[str, dict[str, object]]]] = {}
    for key, entry in files.spawn_refused.items():
        if isinstance(entry, dict):
            groups.setdefault(str(entry.get("role") or "?"), []).append((str(key), entry))
    out: list[OpenStop] = []
    for role, rows in sorted(groups.items()):
        firsts = [t for t in (_parse(e.get("first_at")) for _, e in rows) if t is not None]
        since = min(firsts) if firsts else now
        unit = f"spawn-refused:{role}"
        if now - since < SPAWN_REFUSED_NOTIFY_AFTER and unit not in open_units:
            continue
        keys = sorted(k for k, _ in rows)
        shown = ", ".join(keys[:_SPAWN_REFUSED_LIST])
        if len(keys) > _SPAWN_REFUSED_LIST:
            shown += f" ほか {len(keys) - _SPAWN_REFUSED_LIST} 本"
        exc_types = sorted({str(e.get("exc_type") or "?") for _, e in rows})
        diagnosis = one(
            "spawn_refused",
            role=role,
            exc_type=", ".join(exc_types),
            count=len(keys),
            threads=shown,
        )
        out.append(
            OpenStop(
                notice_id=unit,
                unit=unit,
                since=since,
                next_token=None,
                reason=diagnosis.reason,
                next_action=diagnosis.next_action,
                next_who=diagnosis.next_who,
                causes=diagnosis.causes,
            )
        )
    return out


#: head_skip's terminal stop reasons: the conductor parked the thread on a machine cause (it is the
#: conductor, not a person, that wrote ``NEXT: human``). Mirrors ``conductor.head_skip``'s
#: ``TERMINAL_STOP_REASONS`` minus ``PERSON_TERMINAL_STOP_REASONS``: ``go_gate_to_human`` is a
#: design go waiting on a person's approval, not a machine cause (pinned by
#: tests/test_unified_stop_watchdog_pr2b.py::
#: test_the_machine_parks_are_head_skips_terminal_reasons_and_the_wrappers).
MACHINE_PARKS = frozenset(
    {
        "malformed_handoff",
        "no_handoff_to_human",
        "no_progress_to_human",
        "self_handoff_to_human",
        "stalled_to_human",
    }
)

#: A slot wait is notified after this long, as the wrapper's own notice was (the slot pool's
#: ``wait_notice``); every other held-back launch from the first tick.
DEFERRED_OPEN_AFTER: dict[str, timedelta] = {"slot_wait": timedelta(minutes=30)}


def _open_after(cause: str) -> timedelta:
    return DEFERRED_OPEN_AFTER.get(cause, timedelta(0))


def early_thread_stops(
    files: StateFiles,
    heads: Mapping[str, Any],
    *,
    scope: LoopScope,
    now: datetime,
) -> list[OpenStop]:
    """Thread stops the sweep's own state explains, from the first tick that reads them.

    * a row ``thread:<project>/<thread>`` of ``launch-deferred.json`` (the sweep keeps holding its
      launch back) whose ``head``, when it has one, is still the thread's head: a reason recorded
      on an older head no longer explains the thread (PR #640 gate round 1, objection 3);
    * a head_skip terminal stop in :data:`MACHINE_PARKS` whose head is still the head the run ended
      on (any later message, a person's included, ends it).
    """
    found: dict[str, OpenStop] = {}
    for unit, row in files.launch_deferred.items():
        if not isinstance(row, dict) or not str(unit).startswith("thread:"):
            continue
        cause = str(row.get("cause") or "")
        since = _parse(row.get("since")) or now
        if now - since < _open_after(cause):
            continue
        key = str(unit).removeprefix("thread:")
        project, _, thread_id = key.partition("/")
        if not project or not thread_id:
            continue  # not a "<project>/<thread>" key: it names no thread the ledger knows
        head = heads.get(unit)
        if not deferral_applies(row, head if isinstance(head, dict) else None):
            continue
        diagnosis = explain_thread(
            project,
            thread_id,
            head=head if isinstance(head, dict) else None,
            files=files,
            scope=scope,
            now=now,
        )
        found[str(unit)] = OpenStop(
            notice_id=f"{unit}@deferred:{cause}:{since.isoformat()}",
            unit=str(unit),
            since=since,
            next_token=None,
            reason=diagnosis.reason,
            next_action=diagnosis.next_action,
            next_who=diagnosis.next_who,
            causes=diagnosis.causes,
        )
    by_thread: dict[str, list[str]] = {}
    for unit in heads:
        if str(unit).startswith("thread:"):
            by_thread.setdefault(str(unit).rsplit("/", 1)[-1], []).append(str(unit))
    for thread_id, record in files.head_skip.items():
        if not isinstance(record, dict):
            continue
        reason = str(record.get("terminal_stop_reason") or "")
        at = str(record.get("terminal_head_msg_id") or "")
        if reason not in MACHINE_PARKS or not at:
            continue
        for unit in by_thread.get(str(thread_id), []):
            head = heads.get(unit)
            if unit in found or not isinstance(head, dict) or head.get("last_msg_id") != at:
                continue
            project = unit.removeprefix("thread:").partition("/")[0]
            since = _parse(head.get("posted_at") or head.get("last_activity_at")) or now
            diagnosis = explain_thread(
                project, str(thread_id), head=head, files=files, scope=scope, now=now
            )
            found[unit] = OpenStop(
                notice_id=f"{unit}@park:{at}",
                unit=unit,
                since=since,
                next_token=None,
                reason=diagnosis.reason,
                next_action=diagnosis.next_action,
                next_who=diagnosis.next_who,
                causes=diagnosis.causes,
            )
    return sorted(found.values(), key=lambda s: (s.since, s.unit))


def unwoken_stops(
    rows: Mapping[str, Any], heads: Mapping[str, Any], *, now: datetime
) -> list[OpenStop]:
    """A-2: one stop per wait whose condition has held :data:`~.unwoken.UNWOKEN_AFTER` unwoken.

    ``rows`` are ``unwoken-waits.json``'s (:mod:`~.unwoken`). A row whose head is no longer the
    thread's head is not a stop: the thread moved (the wake, or anyone's message).
    """
    out: list[OpenStop] = []
    for unit, row in sorted(rows.items()):
        if not isinstance(row, dict) or not str(unit).startswith("thread:"):
            continue
        head = heads.get(unit)
        at = str(row.get("head") or "")
        if not at or not isinstance(head, dict) or head.get("last_msg_id") != at:
            continue
        held_since = _parse(row.get("held_since"))
        if held_since is None or now - held_since < UNWOKEN_AFTER:
            continue
        diagnosis = one(
            "blocked_on_unwoken",
            # As the head wrote it (``pr <ref>``), not as the row's key (``pr:<ref>``).
            trigger=str(row.get("trigger") or "?").replace(":", " ", 1),
            fact=row.get("fact") or "-",
            held_since=held_since.isoformat(),
            wake=row.get("wake") or "?",
        )
        out.append(
            OpenStop(
                notice_id=f"{unit}@unwoken:{at}",
                unit=str(unit),
                since=held_since,
                next_token=None,
                reason=diagnosis.reason,
                next_action=diagnosis.next_action,
                next_who=diagnosis.next_who,
                causes=diagnosis.causes,
            )
        )
    return out


def sweep_deferral_stops(files: StateFiles, *, now: datetime) -> list[OpenStop]:
    """One stop per cause that holds the whole sweep back (``host:<cause>`` rows)."""
    out: list[OpenStop] = []
    for unit, row in sorted(files.launch_deferred.items()):
        if not isinstance(row, dict) or not str(unit).startswith("host:"):
            continue
        cause = str(row.get("cause") or "")
        since = _parse(row.get("since")) or now
        if now - since < _open_after(cause):
            continue
        play = deferred_finding(row)
        diagnosis = one(play.code, **dict(play.params))
        name = f"deferred:{cause}"
        out.append(
            OpenStop(
                notice_id=f"{name}@{since.isoformat()}",
                unit=name,
                since=since,
                next_token=None,
                reason=diagnosis.reason,
                next_action=diagnosis.next_action,
                next_who=diagnosis.next_who,
                causes=diagnosis.causes,
            )
        )
    return out


def merge_early(ledger: list[OpenStop], early: list[OpenStop]) -> list[OpenStop]:
    """The ledger's stops with each thread an early stop covers replaced by that early stop."""
    covered = {s.unit for s in early}
    return [s for s in ledger if s.unit not in covered] + early


def hold_is_due(stop: OpenStop, *, now: datetime) -> bool:
    return now - stop.since >= HOLD_NOTIFY_AFTER


def parked_sync_failures(state_dir: Path) -> dict[str, str]:
    """Projects whose parked index is not reaching the board, as blind sources."""
    try:
        data: Any = json.loads((state_dir / PARKED_SYNC_FILE).read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, str] = {}
    for project, entry in data.items():
        if not isinstance(entry, dict):
            continue
        failures = entry.get("failures")
        if isinstance(failures, int) and not isinstance(failures, bool) and failures > 0:
            reason = entry.get("reason") or "unknown"
            words = PLAYBOOK["blind_parked"].reason
            out[f"board-parked:{project}"] = f"{words} ({reason})"
    return out


__all__ = [
    "DEFERRED_OPEN_AFTER",
    "HOLD_NOTIFY_AFTER",
    "HOLD_REMIND_EVERY",
    "MACHINE_PARKS",
    "PARKED_SYNC_FILE",
    "SPAWN_REFUSED_NOTIFY_AFTER",
    "clone_stops",
    "early_thread_stops",
    "hold_is_due",
    "hold_stops",
    "merge_early",
    "parked_sync_failures",
    "spawn_refused_stops",
    "sweep_deferral_stops",
    "unwoken_stops",
]
