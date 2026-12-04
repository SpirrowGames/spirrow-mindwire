"""How each stop ended: an append-only log for "which cause, how often, how long, cleared how".

T-unified-stop-watchdog, design addendum (Takahito confirmed, 2026-12-01): when a stop clears,
the ledger keeps what cleared it -- it moved on its own, a person did something, or unknown. What
the person did is not needed; the log only has to answer "how many times did this cause happen,
and how many hours did it take to clear" later.

Two files under ``<data-dir>/state``, both written by the tick only, under the ledger lock:

* :data:`OPEN_FILE` -- the stops open at the last tick (``notice_id`` -> unit, since, causes).
  The ledger store drops a record when it closes, and the standing stops (clone, hold) have no
  record at all, so the tick keeps its own list to see what disappeared.
* :data:`LOG_FILE` -- one JSON line per cleared stop. Never rewritten.

What cleared a stop (``resolved_by``) is read from facts the tick already has, never guessed from
an author name:

* ``progressed`` (自然に進んだ): a participant moved the unit -- a new message on the thread, a new
  commit or review on the PR (the ledger's close rule (b), "motion"); a clean ``wrong_head`` clone
  that the conductor's clone-recover put back.
* ``human`` (人が対処した): the only path out is a person's act -- a quarantine entry is removed
  only by ``deploy/Clear-Quarantine.ps1`` or a close (Q3, no automatic clear); a hold is lifted
  by ``loop_control_set``.
* ``unknown`` (不明): anything else -- e.g. the PR left the listing (merged into develop by the
  loop, or into main by Takahito, or closed), a thread stopped needing an actor, the conductor
  resumed, a dirty clone was released (a person, or the launch-end clone-retreat).

A unit the tick could not read this time (an unread project's hold) is carried over as still open,
so a read failure never logs a false resolution.
"""

from __future__ import annotations

import contextlib
import json
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from spirrow_mindwire.stall_ledger.notify import OpenStop
from spirrow_mindwire.stall_ledger.store import utc_iso

OPEN_FILE = "stall-open.json"
LOG_FILE = "stall-resolutions.jsonl"
VERSION = 1

PROGRESSED = "progressed"
HUMAN = "human"
UNKNOWN = "unknown"

#: ``resolved_by`` in the words of the notice.
LABEL = {PROGRESSED: "自然に進んだ", HUMAN: "人が対処した", UNKNOWN: "解消の理由は不明"}


@dataclass(frozen=True)
class Resolution:
    notice_id: str
    unit: str
    causes: tuple[str, ...]
    reason: str
    since: str
    first_seen_at: str
    resolved_at: str
    hours: float
    resolved_by: str
    how: str

    def to_json(self) -> dict[str, Any]:
        return {
            "kind": "stop_resolved",
            "notice_id": self.notice_id,
            "unit": self.unit,
            "causes": list(self.causes),
            "reason": self.reason,
            "since": self.since,
            "first_seen_at": self.first_seen_at,
            "resolved_at": self.resolved_at,
            "hours": self.hours,
            "resolved_by": self.resolved_by,
            "how": self.how,
        }


def close_rules(lines: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """``unit`` -> how the ledger closed its record this tick (``motion`` / ``not_needed`` /
    ``gone``), from the tick's ``close`` lines."""
    out: dict[str, str] = {}
    for line in lines:
        if line.get("kind") != "close":
            continue
        unit = str(line.get("record_id") or "").partition("@")[0]
        if unit:
            out[unit] = str(line.get("how") or ("motion" if line.get("rule") == "b" else "a"))
    return out


def classify(unit: str, entry: Mapping[str, Any], how: str | None) -> tuple[str, str]:
    """``(resolved_by, how)`` for a stop that is no longer open."""
    kind = unit.partition(":")[0]
    if kind == "quarantine":
        return HUMAN, "quarantine entry removed"
    if kind == "hold":
        return HUMAN, "hold lifted"
    if kind == "clone":
        # The conductor's clone-recover puts a clean wrong_head back by itself. Any other release
        # may be a person or the launch-end clone-retreat: not told apart here.
        if entry.get("clone_reason") == "wrong_head":
            return PROGRESSED, "clone recovered (wrong_head)"
        return UNKNOWN, f"clone released ({entry.get('clone_reason')})"
    if how == "motion" and kind in ("thread", "pr"):
        return PROGRESSED, "participant motion"
    return UNKNOWN, how or "no longer listed"


def _load_open(path: Path) -> dict[str, dict[str, Any]] | None:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict) or raw.get("version") != VERSION:
        return None
    stops = raw.get("stops")
    return dict(stops) if isinstance(stops, dict) else None


def open_units(state_dir: Path) -> set[str]:
    """The units open at the last tick (empty when :data:`OPEN_FILE` is missing or unreadable)."""
    stops = _load_open(state_dir / OPEN_FILE) or {}
    return {str(e.get("unit")) for e in stops.values() if isinstance(e, dict) and e.get("unit")}


def _hours(since: str, now: datetime) -> float:
    try:
        start = datetime.fromisoformat(since.replace("Z", "+00:00"))
    except ValueError:
        return -1.0
    return round((now - start).total_seconds() / 3600, 2)


def track(
    state_dir: Path,
    stops: Sequence[OpenStop],
    *,
    lines: Iterable[Mapping[str, Any]],
    now: datetime,
    carry: Iterable[str] = (),
    clone_reasons: Mapping[str, str] | None = None,
) -> list[Resolution]:
    """Compare with the last tick, append what cleared to :data:`LOG_FILE`, save the open set.

    ``carry``: units this tick could not judge -- kept open as they were. A missing or unreadable
    :data:`OPEN_FILE` (the first tick) starts the list without logging anything.
    """
    open_path = state_dir / OPEN_FILE
    previous = _load_open(open_path)
    stamp = utc_iso(now)
    carried = set(carry)
    current: dict[str, dict[str, Any]] = {}
    for stop in stops:
        before = (previous or {}).get(stop.notice_id, {})
        entry: dict[str, Any] = {
            "unit": stop.unit,
            "since": utc_iso(stop.since),
            "first_seen_at": before.get("first_seen_at") or stamp,
            "causes": list(stop.causes),
            "reason": stop.reason,
        }
        if clone_reasons and stop.unit in clone_reasons:
            entry["clone_reason"] = clone_reasons[stop.unit]
        current[stop.notice_id] = entry
    resolved: list[Resolution] = []
    if previous is not None:
        rules = close_rules(lines)
        for notice_id, entry in previous.items():
            if notice_id in current or not isinstance(entry, dict):
                continue
            unit = str(entry.get("unit") or notice_id.partition("@")[0])
            if unit in carried:
                current[notice_id] = entry
                continue
            by, how = classify(unit, entry, rules.get(unit))
            resolved.append(
                Resolution(
                    notice_id=notice_id,
                    unit=unit,
                    causes=tuple(entry.get("causes") or ()),
                    reason=str(entry.get("reason") or ""),
                    since=str(entry.get("since") or ""),
                    first_seen_at=str(entry.get("first_seen_at") or ""),
                    resolved_at=stamp,
                    hours=_hours(str(entry.get("since") or ""), now),
                    resolved_by=by,
                    how=how,
                )
            )
    if resolved:
        with (state_dir / LOG_FILE).open("a", encoding="utf-8") as log:
            for item in resolved:
                log.write(json.dumps(item.to_json(), ensure_ascii=False) + "\n")
    body = {"version": VERSION, "updated_at": stamp, "stops": current}
    tmp = open_path.with_name(open_path.name + ".tmp")
    with contextlib.suppress(OSError):
        tmp.write_text(json.dumps(body, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(tmp, open_path)
    return resolved


def summarize(path: Path) -> dict[str, dict[str, Any]]:
    """Per cause: how many stops cleared, by what, and the median / max hours. For reports."""
    groups: dict[str, list[dict[str, Any]]] = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return {}
    for raw in text.splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if not isinstance(row, dict):
            continue
        causes = row.get("causes") or ["unknown"]
        for cause in causes:
            groups.setdefault(str(cause), []).append(row)
    out: dict[str, dict[str, Any]] = {}
    for cause, rows in sorted(groups.items()):
        hours = sorted(float(r.get("hours", 0)) for r in rows)
        by: dict[str, int] = {}
        for r in rows:
            by[str(r.get("resolved_by"))] = by.get(str(r.get("resolved_by")), 0) + 1
        out[cause] = {
            "count": len(rows),
            "resolved_by": by,
            "median_hours": hours[len(hours) // 2],
            "max_hours": hours[-1],
        }
    return out


__all__ = [
    "HUMAN",
    "LABEL",
    "LOG_FILE",
    "OPEN_FILE",
    "PROGRESSED",
    "UNKNOWN",
    "Resolution",
    "classify",
    "close_rules",
    "open_units",
    "summarize",
    "track",
]
