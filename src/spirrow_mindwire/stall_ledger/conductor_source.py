"""The conductor itself as a watched unit: is the sweep still completing ticks?

Spec: T-unified-stop-watchdog (Takahito, 2026-11-30). Thread units cannot see a conductor that
stopped as a whole: on 2026-11-25 09:12 -> 11-26 09:36 JST the scheduled task produced no run for
24h and nothing noticed, and a tick that dies on an exception before its summary line (exit 1)
leaves only a log line. This source reads the newest ``conductor-<date>.log`` and takes the time of
its last ``tick elapsed=`` line -- the line the wrapper writes when a tick finishes -- as the unit's
motion. ``N`` is :data:`T_CONDUCTOR_TICK`.

It reads the log file only (no process inspection, no state file the wrapper might stop writing for
an unrelated reason). The stall ledger runs as its own scheduled task, so it keeps running when the
conductor's task does not.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from spirrow_mindwire.stall_ledger.adapters import (
    ADAPTER_FORMAT_VERSION,
    MarkerCheck,
    MotionEvent,
    MotionType,
    SourceResult,
    UnitObservation,
    Unverifiable,
    _failed,
)
from spirrow_mindwire.stall_ledger.classifier import ClassifierInput
from spirrow_mindwire.stall_ledger.heartbeat import FetchOutcome, SourceReport
from spirrow_mindwire.stall_ledger.model import Unit, UnitKind

#: No finished tick for this long = the conductor is stopped. A normal tick takes ~2 min and the
#: task fires every minute; the longest tick measured in 2026-11 was ~68 min (a role run of 13
#: rounds inside one tick), so 90 min stays quiet for a long but live tick.
T_CONDUCTOR_TICK = timedelta(minutes=90)

#: A planned-stop marker (the weekly reboot's ``conductor-stopped.txt``) younger than this is a
#: declared wait: the unit does not open. An older one is a stop like any other -- a reboot whose
#: resume step failed must not keep the conductor silent for good.
T_PLANNED_STOP_MAX = timedelta(hours=6)

#: How much of the end of the newest log is read. A tick writes well under 1 MB.
TAIL_BYTES = 2_000_000

_LINE = re.compile(
    r"^\[(?P<at>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}[+-]\d{2}:\d{2})\] \[wrapper\] tick elapsed="
)
_LOG_NAME = re.compile(r"\Aconductor-\d{4}-\d{2}-\d{2}\.log\Z")


def last_tick_at(text: str) -> datetime | None:
    """The time of the last ``tick elapsed=`` line in ``text``."""
    found: datetime | None = None
    for line in text.splitlines():
        m = _LINE.match(line)
        if m is not None:
            found = datetime.fromisoformat(m.group("at"))
    return found


def _read_tail(path: Path) -> str:
    with path.open("rb") as fh:
        fh.seek(0, 2)
        size = fh.tell()
        fh.seek(max(0, size - TAIL_BYTES))
        return fh.read().decode("utf-8", errors="replace")


@dataclass
class ConductorTickAdapter:
    """One unit, ``conductor:<host>``, whose motion is the last finished tick."""

    log_dir: Path
    host: str
    planned_stop_markers: tuple[Path, ...] = ()
    name: str = field(default="conductor")

    def planned_stop_since(self, now: datetime) -> datetime | None:
        """mtime of a fresh planned-stop marker, ``None`` if there is none (or it is too old)."""
        for marker in self.planned_stop_markers:
            try:
                since = datetime.fromtimestamp(marker.stat().st_mtime).astimezone()
            except OSError:
                continue
            if now - since <= T_PLANNED_STOP_MAX:
                return since
        return None

    @property
    def unit(self) -> Unit:
        return Unit(UnitKind.CONDUCTOR, self.host)

    def scope(self, unit: Unit) -> bool:
        return unit.kind == UnitKind.CONDUCTOR

    async def fetch(self) -> SourceResult:
        try:
            logs = sorted(p for p in self.log_dir.iterdir() if _LOG_NAME.match(p.name))
        except OSError:
            return _failed(self.name, FetchOutcome.FILE_MISSING, self.scope, self)
        # The newest log may have no finished tick yet (just after midnight): look back one file.
        at: datetime | None = None
        baseline: datetime | None = None
        for path in reversed(logs[-2:]):
            try:
                text = _read_tail(path)
            except OSError:
                continue
            at = last_tick_at(text)
            if baseline is None:
                baseline = datetime.fromtimestamp(path.stat().st_mtime).astimezone()
            if at is not None:
                break
        if baseline is None:
            return _failed(self.name, FetchOutcome.FILE_MISSING, self.scope, self)
        motion: tuple[MotionEvent, ...] = ()
        if at is not None:
            motion = (MotionEvent(MotionType.HEAD_PUSH, f"tick@{at.isoformat()}", at),)
        # With no finished tick in the last two logs the floor is far in the past, so the unit
        # opens at once (the loud side).
        floor = at if at is not None else baseline - T_CONDUCTOR_TICK - timedelta(seconds=1)
        obs = UnitObservation(
            unit=self.unit,
            needs_actor=self.planned_stop_since(datetime.now().astimezone()) is None,
            n=T_CONDUCTOR_TICK,
            classifier_input=ClassifierInput(),
            motion=motion,
            baseline_at=floor,
        )
        return SourceResult(
            report=SourceReport(
                name=self.name,
                fetch_outcome=FetchOutcome.OK,
                examined=1,
                recognized=1,
                unrecognized=0,
                observed_format_version=ADAPTER_FORMAT_VERSION,
            ),
            observations=(obs,),
            unobservable=frozenset(),
            complete=True,
            scope=self.scope,
            checker=self,
        )

    async def check_marker(self, unit: Unit, event: MotionEvent) -> MarkerCheck:
        del unit, event
        return Unverifiable("fetch_failed")


__all__ = ["T_CONDUCTOR_TICK", "T_PLANNED_STOP_MAX", "ConductorTickAdapter", "last_tick_at"]
