"""Executor pool, unit 4 (ADR-2026-10-09-23 §7): the ledger, the selector and the Conductor's
local executor state.

Without ``[executors]`` the implicit ledger (this machine, ``*``, slots 1, local) runs through the
same selector and behaves exactly as before the pool existed (INV-0, §7 (d)).
"""

from .ledger import Executor, Ledger, LedgerError, build_ledger, implicit_ledger
from .select import (
    Candidate,
    Dispatch,
    Observation,
    Outcome,
    Park,
    ProjectClones,
    Wait,
    select_executor,
)
from .state import ExecutorStateStore, ThreadExecState, TimerPark, advance_timers

__all__ = [
    "Candidate",
    "Dispatch",
    "Executor",
    "ExecutorStateStore",
    "Ledger",
    "LedgerError",
    "Observation",
    "Outcome",
    "Park",
    "ProjectClones",
    "ThreadExecState",
    "TimerPark",
    "Wait",
    "advance_timers",
    "build_ledger",
    "implicit_ledger",
    "select_executor",
]
