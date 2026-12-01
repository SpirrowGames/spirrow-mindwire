"""A run whose spawn was refused before any role started must not count as a launch.

T-naysayer-attestation-preflight-counts-toward-stall (Bohr msg-10329 v1, msg-10331 v2,
msg-10333 v2.1; go Einstein). The gap left by T-preflight-failure-counts-toward-stall: a
round-1 ``NaysayerSdkSpawnError`` (attestation preflight failed) ended the run with exit 1
although nothing was spawned, and the sweep counted it toward ``launches_same_head`` —
the msg-9782 shape ("the role went silent") again.

The rule, all three conditions required (D-2'' — a missing one keeps exit 1, i.e. "counted"):

1. the conductor recorded a :class:`SpawnRefusedRecord` in its stop slot — it does so only
   when :meth:`Conductor._spawn` saw a
   :class:`~spirrow_mindwire.exceptions.SpawnRefusedBeforeStart` and no role had been spawned
   earlier in the run (relay posts are not spawns and do not count, Obj-1-2);
2. the exception that ended the run carries that marker in its ``__cause__`` / ``__context__``
   chain;
3. there is no adapter-error snapshot and no SDK error signal (either means a turn ran).

A spawn attempt that timed out earlier in the run leaves its start state unknown (a process
may exist whose handle never came back), so a later refusal is not recorded either (PR #626
gate round 1, objection 1).

Then ``loop_runner.main`` prints one :data:`SPAWN_REFUSED_PAYLOAD_PREFIX` row and exits
:data:`SPAWN_REFUSED_BEFORE_START_EXIT_CODE`.

**What the sweep does with it (Takahito, 2026-12-02).** A launch deferral, not a failure: the
LAUNCH is reverted (not counted toward ``launches_same_head``), retry-pending is untouched, and
the thread is **not quarantined**. The candidate is tried again after a growing delay (5 min,
10 min, then every 15 min — the pre-start check calls the backend once, so not every tick),
kept in ``state/spawn-refused.json``. The stall-ledger reads that file and, once refusals have
lasted an hour, notifies **once per cause** (the role and the threads it holds up), and once
more on recovery.

This replaces, for this failure only, how Tier-C msg-970 §2 made the failure loud: msg-970 §2
accepted the daemon's non-zero exit because the wrapper turned it into a quarantine and a
Discord notice. The notice now comes from the watchdog instead of from quarantine — no role
was started, so holding the thread for a human clear was heavier than the failure (on
2026-12-01 a backend outage alone parked two threads, and the second stalled right after its
clear). What msg-970 §2 protects is unchanged: an unattested naysayer still never posts, and
the failure is still never silent. If the sweep cannot revert the LAUNCH, "not counted" is not
established and the run keeps the generic exit-1 path (retry once, then quarantine).
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass

from ..exceptions import SpawnRefusedBeforeStart

# 1-14 are taken (see tests/test_spawn_refused_before_start.py, which pins the wrapper's copy).
SPAWN_REFUSED_BEFORE_START_EXIT_CODE = 15
SPAWN_REFUSED_PAYLOAD_PREFIX = "MINDWIRE_SPAWN_REFUSED_PAYLOAD "
# The detail is for a human reading a notification; the traceback above it carries the rest.
_DETAIL_CAP = 500


@dataclass(frozen=True)
class SpawnRefusedRecord:
    """What the conductor saw when a first spawn of the run was refused before start."""

    role: str
    exc_type: str
    detail: str

    def payload(self) -> dict[str, str]:
        return {"role": self.role, "exc_type": self.exc_type, "detail": self.detail}


def spawn_refused_record(role: str, exc: BaseException) -> SpawnRefusedRecord:
    """Build the record for ``exc``; the detail is one line, capped."""
    detail = " ".join(str(exc).split())
    if len(detail) > _DETAIL_CAP:
        detail = detail[: _DETAIL_CAP - 1] + "…"
    return SpawnRefusedRecord(role=role, exc_type=type(exc).__name__, detail=detail)


def chain_has_spawn_refusal(exc: BaseException) -> bool:
    """Whether ``exc`` or anything on its ``__cause__`` / ``__context__`` chain is the marker."""
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        cur = stack.pop()
        if id(cur) in seen:
            continue
        seen.add(id(cur))
        if isinstance(cur, SpawnRefusedBeforeStart):
            return True
        for nxt in (cur.__cause__, cur.__context__):
            if nxt is not None:
                stack.append(nxt)
    return False


def emit_spawn_refused_payload(record: SpawnRefusedRecord) -> None:
    """Print the one ``MINDWIRE_SPAWN_REFUSED_PAYLOAD <json>`` row the sweep's notice reads."""
    sys.stdout.write(f"{SPAWN_REFUSED_PAYLOAD_PREFIX}{json.dumps(record.payload())}\n")
    sys.stdout.flush()


__all__ = [
    "SPAWN_REFUSED_BEFORE_START_EXIT_CODE",
    "SPAWN_REFUSED_PAYLOAD_PREFIX",
    "SpawnRefusedRecord",
    "chain_has_spawn_refusal",
    "emit_spawn_refused_payload",
    "spawn_refused_record",
]
