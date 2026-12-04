"""Stall ledger — level-triggered detector for units whose next actor was never summoned.

The spec is the ``T-stalled-pr-has-no-detector`` design thread; the concrete confirmations
this module implements are Bohr's msg-2470 (D-1'/D-2'/D-4'/D-5' + §7 differential
definition). Einstein's approval to move to implementation is msg-2477 (``NEXT: Heisenberg``).

Deliverables carried here (v1' §8, the three that do not depend on the sibling
``T-digest-exceeds-discord-limit-and-is-dropped`` landing):

    #1 — stall ledger (§3 predicates · §5 record · §4 classification)
    #4 — ``refireable`` auto-refire (D-5' single automatic remedy; never wired, its unit was
         removed in T-unified-stop-watchdog PR-3 — the class value stays, as it is persisted)
    #6 — ``failure_class`` extraction + persistence at quarantine time

All three share one asymmetry, from msg-2354 §5 forward: *quiet failure is worse than
noisy failure*. Every default in this module is picked so that when the module is
uncertain, the record it produces is louder — not that it is silently dropped.

The remedy bookkeeping that #4 was to use -- ``remedy_attempts``, the loop-vs-participant
``origin`` predicate, its time windows and the remedy marker read back on an untrusted
open -- had no writer and was removed (T-unified-stop-watchdog msg-10651).

The design's load-bearing invariants (msg-2470 §2-2, msg-2474 §1):

    INV-0   Existing notifications report units whose state has CHANGED (edge-triggered).
            This ledger reports units whose state has NOT changed (level-triggered).

    INV-1'  ``last_participant_motion_at`` is the newest motion event a source lists,
            floored at the unit's baseline. It does not enter any other judgement.

    INV-2   ``close`` is origin-blind AND author-blind. A record closes when
            (a) ``needs_actor(unit)`` becomes false, or (b) ``last_participant_motion_at``
            exceeds ``stall_epoch_start``. Neither condition mentions who did what.

    INV-4   Any state that removes a unit from scan MUST have a time-based automatic
            exit. Its expiry clock is timestamped BEFORE the dangerous operation runs.
"""

from spirrow_mindwire.stall_ledger.classifier import Class, classify
from spirrow_mindwire.stall_ledger.failure_class import classify_failure
from spirrow_mindwire.stall_ledger.heartbeat import (
    T_HEARTBEAT,
    FetchOutcome,
    HealthState,
    HeartbeatRecord,
    SourceReport,
    build_open_pr_query,
    derive_state,
    is_stale,
    render_digest_lines,
)
from spirrow_mindwire.stall_ledger.model import (
    StallRecord,
    Unit,
    UnitKind,
)
from spirrow_mindwire.stall_ledger.predicates import N_THRESHOLDS, stalled

__all__ = [
    "N_THRESHOLDS",
    "T_HEARTBEAT",
    "Class",
    "FetchOutcome",
    "HealthState",
    "HeartbeatRecord",
    "SourceReport",
    "StallRecord",
    "Unit",
    "UnitKind",
    "build_open_pr_query",
    "classify",
    "classify_failure",
    "derive_state",
    "is_stale",
    "render_digest_lines",
    "stalled",
]
