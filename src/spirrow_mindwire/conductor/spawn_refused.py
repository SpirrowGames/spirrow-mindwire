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

Then ``loop_runner.main`` prints one :data:`SPAWN_REFUSED_PAYLOAD_PREFIX` row and exits
:data:`SPAWN_REFUSED_BEFORE_START_EXIT_CODE`. The sweep reverts the LAUNCH and otherwise
treats the run exactly as exit 1 — retry once, then quarantine and Discord, held until a
human runs ``Clear-Quarantine`` (D-3'): the fail-loud handling of an unattested naysayer
(Tier-C msg-970 §2, as summarised in ``adapters/naysayer_sdk.py``) is kept, and only the
LAUNCH bookkeeping changes.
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
