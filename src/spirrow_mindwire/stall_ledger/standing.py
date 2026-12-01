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
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.stall_ledger.adapters import ProjectControl
from spirrow_mindwire.stall_ledger.notify import OpenStop
from spirrow_mindwire.stall_ledger.playbook import PLAYBOOK, one
from spirrow_mindwire.stall_ledger.reasons import StateFiles

#: A hold older than this is notified (the board shows every hold from the start).
HOLD_NOTIFY_AFTER = timedelta(days=3)
#: A hold is often deliberate (a manual lane drives the project; spirrow-voxelworld has been held
#: since 2026-11-22 for that). After the first notice it is repeated weekly, not daily.
HOLD_REMIND_EVERY = timedelta(days=7)

PARKED_SYNC_FILE = "board-parked-sync.json"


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
        since = _parse(entry.get("since")) or now
        detail = entry.get("detail")
        diagnosis = one(
            "clone_dirty",
            why=entry.get("reason") or "?",
            detail=f": {detail}" if detail else "",
            where=entry.get("repo_dir") or key,
        )
        out.append(
            OpenStop(
                notice_id=f"clone:{key}@{entry.get('since') or ''}",
                unit=f"clone:{key}",
                since=since,
                next_token=None,
                reason=diagnosis.reason,
                next_action=diagnosis.next_action,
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
                causes=diagnosis.causes,
            )
        )
    return out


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
    "HOLD_NOTIFY_AFTER",
    "HOLD_REMIND_EVERY",
    "PARKED_SYNC_FILE",
    "clone_stops",
    "hold_is_due",
    "hold_stops",
    "parked_sync_failures",
]
