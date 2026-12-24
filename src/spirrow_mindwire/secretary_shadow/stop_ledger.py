"""R-stop — the conductor's observation ledger of stops (secretary shadow, stage S)..

Design: Bohr msg-12851 §1 (R-stop, ``<data_dir>/state/stop_ledger.jsonl``), msg-12853 §1
(control, S2, the common exclusion and its inspected range), msg-12855 §1 (the R-turn end
boundary), msg-13471 §2 (PR-4 scope) and msg-13474 (G3 reference revised: the G3 result is copied
into the R-stop row itself; ``not_evaluated`` is decided by the stop path, never by an empty
memory state). Einstein's go: msg-13472 (round 19) and the round-20 reply to msg-13474.

This module holds the G3 reference (:func:`g3_reference`), the row (:func:`build_stop_row`) and
the writer (:class:`StopLedger`). The conductor wiring and the evaluator side are later slices
of PR-4.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .turn_ledger import LOCK_WAIT_S, LedgerSnapshot, TurnLedger, Writer, file_writer

_log = logging.getLogger(__name__)

#: Version of the R-stop row layout.
STOP_ROW_V = 1
STOP_LEDGER_FILENAME = "stop_ledger.jsonl"
#: ``origin_missing_reason`` when the stop's ``last_msg_id`` is neither the head saved this round
#: nor a post the conductor made in this round, or that head cannot be hashed (msg-13483 §2,
#: msg-13621 §1 (c)): ``origin_sha256`` is then ``None``, never a guess.
ORIGIN_UNAVAILABLE = "origin_unavailable"


class G3State(StrEnum):
    """The three G3 states of msg-13474 §2."""

    EVALUATED = "evaluated"
    NOT_EVALUATED = "not_evaluated"
    MISSING = "missing"


class G3MissingReason(StrEnum):
    NO_RESULT = "no_result"
    OTHER_HEAD = "other_head"


@dataclass(frozen=True)
class G3Result:
    """One G3 consult as the conductor holds it: ``_proceed_veto`` plus its close reason.

    ``matched_rule`` / ``should_ask_human`` are ``None`` when the Decider's return value does not
    carry them (msg-13474 §3); they are never filled in here.
    """

    head_msg_id: str
    vetoed: bool
    ask_score: float | None
    close_reason: str | None = None
    matched_rule: str | None = None
    should_ask_human: bool | None = None


def g3_reference(
    *, g3_on_path: bool, origin_msg_id: str, result: G3Result | None
) -> dict[str, Any]:
    """The ``g3`` field of an R-stop row.

    ``g3_on_path`` says whether the stop path is one where G3 is consulted; the caller takes it
    from the conductor's own target test, so this function never re-derives it (Obj-20-2).

    * not on the path → ``not_evaluated``, whatever ``result`` holds;
    * on the path, no result → ``missing`` / ``no_result``;
    * on the path, a result for another head → ``missing`` / ``other_head``;
    * on the path, a result for ``origin_msg_id`` → ``evaluated`` with the copied values.

    (``tests/test_secretary_shadow_stop_ledger.py::test_g3_reference_states``.)
    """
    empty: dict[str, Any] = {
        "missing_reason": None,
        "head_msg_id": None,
        "vetoed": None,
        "ask_score": None,
        "close_reason": None,
        "matched_rule": None,
        "should_ask_human": None,
    }
    if not g3_on_path:
        return {"state": str(G3State.NOT_EVALUATED), **empty}
    if result is None:
        return {
            "state": str(G3State.MISSING),
            **empty,
            "missing_reason": str(G3MissingReason.NO_RESULT),
        }
    if not origin_msg_id or result.head_msg_id != origin_msg_id:
        return {
            "state": str(G3State.MISSING),
            **empty,
            "missing_reason": str(G3MissingReason.OTHER_HEAD),
            "head_msg_id": result.head_msg_id,
        }
    return {
        "state": str(G3State.EVALUATED),
        "missing_reason": None,
        "head_msg_id": result.head_msg_id,
        "vetoed": result.vetoed,
        "ask_score": result.ask_score,
        "close_reason": result.close_reason,
        "matched_rule": result.matched_rule,
        "should_ask_human": result.should_ask_human,
    }


@dataclass(frozen=True)
class InspectedRange:
    """The range the common exclusion was checked over (msg-12853 §1)."""

    first_msg_id: str | None
    last_msg_id: str | None
    count: int
    whole_thread: bool


def build_stop_row(
    *,
    project: str,
    thread: str,
    origin_msg_id: str | None,
    origin_sha256: str | None,
    stop_msg_id: str | None,
    observed_at: str,
    stop_reason: str,
    boundary: LedgerSnapshot,
    control: str,
    s2_applied: bool | None,
    common_exclusion_hit: bool | None,
    inspected: InspectedRange | None,
    g3: dict[str, Any],
    origin_missing_reason: str | None = None,
) -> dict[str, Any]:
    """One R-stop row. ``boundary`` is the R-turn end boundary taken at the stop (msg-12855 §1).

    ``None`` is written for a value the writer does not hold, never a made-up one (msg-13474 §3):
    the conductor passes ``None`` for ``s2_applied`` / ``common_exclusion_hit`` / ``inspected``,
    which it does not compute (msg-13483 §3), and ``origin_sha256=None`` with
    ``origin_missing_reason=ORIGIN_UNAVAILABLE`` when it has no matching head (§2).

    (``tests/test_secretary_shadow_stop_ledger.py::test_build_stop_row_fields``.)
    """
    return {
        "kind": "stop",
        "stop_row_v": STOP_ROW_V,
        "project": project,
        "thread": thread,
        "origin_msg_id": origin_msg_id,
        "origin_sha256": origin_sha256,
        "origin_missing_reason": origin_missing_reason,
        "stop_msg_id": stop_msg_id,
        "observed_at": observed_at,
        "order": ["origin", "stop"],
        "stop_reason": stop_reason,
        "epoch": boundary.epoch,
        "max_seq": boundary.max_seq,
        "unwritten_pending": boundary.unwritten_pending,
        "control": control,
        "s2_applied": s2_applied,
        "common_exclusion_hit": common_exclusion_hit,
        "inspected": None
        if inspected is None
        else {
            "first_msg_id": inspected.first_msg_id,
            "last_msg_id": inspected.last_msg_id,
            "count": inspected.count,
            "whole_thread": inspected.whole_thread,
        },
        "g3": g3,
    }


class StopLedger:
    """Appends R-stop rows to ``<data_dir>/state/stop_ledger.jsonl`` (msg-12851 §1).

    Writing is observation, never gating (msg-13471 §2.3): a failed write is logged at WARNING,
    reported to ``turn_ledger`` as a diagnostic ``gap`` row, and :meth:`append` returns ``False``
    without raising, also when that ``gap`` write fails too (Obj-19-1;
    ``tests/test_secretary_shadow_stop_ledger.py::test_both_writes_failing_never_raises``).
    ``writer`` is injectable for tests; by default rows go to ``path`` under the same kind of
    cross-process append lock R-turn uses.
    """

    def __init__(
        self,
        turn_ledger: TurnLedger,
        path: Path | None = None,
        *,
        writer: Writer | None = None,
        lock_wait_s: float = LOCK_WAIT_S,
    ) -> None:
        if writer is None:
            if path is None:
                raise ValueError("StopLedger needs a path or a writer")
            writer = file_writer(path, lock_wait_s)
        self._write = writer
        self._turn_ledger = turn_ledger

    def boundary(self) -> LedgerSnapshot:
        """The R-turn end boundary at this moment (msg-12855 §1), from the paired turn ledger."""
        return self._turn_ledger.snapshot()

    def append(self, row: dict[str, Any]) -> bool:
        """Write one R-stop row; ``True`` only when the writer returned normally for it."""
        try:
            self._write(json.dumps(row, ensure_ascii=False, sort_keys=True))
        except Exception as exc:  # observation never gates
            _log.warning("stop ledger: write failed: %s", exc)
            try:
                self._turn_ledger.stop_write_failed(
                    project=str(row.get("project")),
                    thread=str(row.get("thread")),
                    stop_reason=str(row.get("stop_reason")),
                )
            except Exception as gap_exc:  # the gap row is auxiliary only
                _log.warning("stop ledger: gap report failed: %s", gap_exc)
            return False
        return True
