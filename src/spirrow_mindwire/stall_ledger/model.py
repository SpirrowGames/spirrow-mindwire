"""Ledger domain model — units, class history, and stall records.

The record schema is Bohr's msg-2470 §5-1. Its ``remedy_attempts`` list belonged to the
D-5' auto-refire, which was never wired and has been removed (T-unified-stop-watchdog
msg-10651); stored records still carry the key, see :func:`.store.new_record_json`.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum


class UnitKind(StrEnum):
    """Units the ledger enumerates. Same values as the identifier prefixes in §3-2."""

    PR = "pr"
    THREAD = "thread"
    QUARANTINE = "quarantine"
    #: The conductor's own liveness (T-unified-stop-watchdog): its last finished tick.
    CONDUCTOR = "conductor"


@dataclass(frozen=True)
class Unit:
    """A ``(kind, id)`` unit the ledger reasons about (§3-2)."""

    kind: UnitKind
    identifier: str  # e.g. "spirrow-mindwire#206", "spirrow-mindwire/T-foo", ...

    @property
    def key(self) -> str:
        return f"{self.kind.value}:{self.identifier}"


@dataclass
class ClassEntry:
    """One row in a record's ``class_history[]`` (msg-2470 §5-1)."""

    at: datetime
    klass: str  # one of ``Class`` values, but stored as string for JSON round-trips


@dataclass
class StallRecord:
    """The ledger's record type (msg-2470 §5-1).

    Identity is ``(unit, stall_epoch_start)`` — msg-2470 §2-2. Neither the class nor the
    condition-first-seen-at is part of identity, so a record does NOT rejuvenate when
    the class is re-evaluated.
    """

    unit: Unit
    stall_epoch_start: datetime  # never rewritten after the record is opened
    condition_first_seen_at: datetime
    klass: str  # current class (from Class values); rewritten each scan
    class_history: list[ClassEntry] = field(default_factory=list)
    ladder_stage: str = "initial"
    flags: list[str] = field(default_factory=list)
    evidence: dict[str, object] = field(default_factory=dict)

    @property
    def record_id(self) -> str:
        return f"{self.unit.key}@{self.stall_epoch_start.isoformat()}"

    def age(self, now: datetime) -> timedelta:
        """The record's age, from ``stall_epoch_start``."""

        return now - self.stall_epoch_start
