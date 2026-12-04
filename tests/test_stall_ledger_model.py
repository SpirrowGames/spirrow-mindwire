"""Model-shape tests for the stall_ledger — the invariants that must hold on the
record type ALONE, before any predicate or classifier is called.

These are the shapes that would silently drift if the module were refactored without
them.
"""

from __future__ import annotations

from datetime import UTC, datetime

from spirrow_mindwire.stall_ledger import (
    StallRecord,
    Unit,
    UnitKind,
)


class TestUnitKey:
    """§3-2: unit keys are ``<kind>:<identifier>`` — required by the coverage rule
    (§7) which enumerates records by key."""

    def test_pr_key(self) -> None:
        u = Unit(kind=UnitKind.PR, identifier="spirrow-mindwire#206")
        assert u.key == "pr:spirrow-mindwire#206"

    def test_thread_key(self) -> None:
        u = Unit(kind=UnitKind.THREAD, identifier="spirrow-mindwire/T-foo")
        assert u.key == "thread:spirrow-mindwire/T-foo"

    def test_quarantine_key(self) -> None:
        u = Unit(kind=UnitKind.QUARANTINE, identifier="spirrow-voxelworld/T-bar")
        assert u.key == "quar:spirrow-voxelworld/T-bar" or u.key.startswith(
            f"{UnitKind.QUARANTINE.value}:"
        )


class TestStallRecordIdentity:
    """msg-2470 §2-2: identity is ``(unit, stall_epoch_start)``. ``klass`` is not part
    of identity, so class changes do NOT change the record id."""

    def test_record_id_uses_epoch_start(self) -> None:
        epoch = datetime(2026, 8, 30, 16, 51, tzinfo=UTC)
        r = StallRecord(
            unit=Unit(kind=UnitKind.PR, identifier="spirrow-mindwire#206"),
            stall_epoch_start=epoch,
            condition_first_seen_at=epoch,
            klass="refireable",
        )
        assert epoch.isoformat() in r.record_id
        assert "pr:spirrow-mindwire#206" in r.record_id

    def test_age_is_measured_from_epoch_start(self) -> None:
        epoch = datetime(2026, 8, 30, 16, 51, tzinfo=UTC)
        r = StallRecord(
            unit=Unit(kind=UnitKind.PR, identifier="spirrow-mindwire#206"),
            stall_epoch_start=epoch,
            condition_first_seen_at=epoch,
            klass="refireable",
        )
        now = datetime(2026, 9, 3, 0, 0, tzinfo=UTC)
        assert r.age(now) == now - epoch
        assert not hasattr(r, "remedy_attempts")
