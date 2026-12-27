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

import itertools
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any

from .turn_ledger import LOCK_WAIT_S, LedgerSnapshot, TurnLedger, Writer, file_writer

_log = logging.getLogger(__name__)

#: Version of the R-stop row layout. v2 (msg-13890 §1-2): the stop-time observation fields of
#: :func:`stop_observation`, ``g3.matched_rule`` from the Decider, no ``g3.should_ask_human``
#: (``ask_score`` is the one source). The producer of this version has no S2 switch, so
#: ``s2_applied`` is always ``false``; the PR that brings S2 bumps this version and wires
#: ``s2_applied`` to the switch itself. A row of an older version is not filled in later.
#: v3 (Bohr msg-14413 §1, msg-14415): each ``posts_after_origin`` entry may carry
#: ``roster_role`` — the role the post's author had in the conductor's roster when the stop was
#: observed (``null`` when the roster was read and the author is not on it). The key is left out
#: when no roster was available or the author is not a string, never filled from an empty roster.
STOP_ROW_V = 3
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
        **EMPTY_OBSERVATION,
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


# --- PR-5a: stop-time observation from one re-read after the stop (Bohr msg-13890 §1) -------

#: ``*_missing_reason`` values of the stop-time observation (msg-13890 §1, Einstein round 28).
STOP_READ_FAILED = "stop_read_failed"
OBSERVATION_FAILED = "observation_failed"
BOUNDARY_UNKNOWN = "boundary_unknown"
ORDER_UNVERIFIED = "order_unverified"
ORIGIN_CHANGED = "origin_changed"
#: The ``TIER-C:`` labels of the common exclusion (msg-12853 §1); ``unsure:*`` by prefix.
COMMON_EXCLUSION_LABELS = frozenset({"cost", "irreversible", "security"})
_SECURITY_BASIS_RE = r"\A\s*SECURITY-BASIS\s*:"


#: The observation fields as :func:`build_stop_row` writes them before the re-read.
EMPTY_OBSERVATION: dict[str, Any] = {
    "inspected": None,
    "common_exclusion_hit": None,
    "exclusion_hit_ids": None,
    "posts_after_origin": None,
    "after_stop_count": None,
    "observation_missing_reason": None,
}


def _msg_number(msg_id: str) -> int | None:
    import re

    match = re.search(r"\A\D+(\d+)\Z", msg_id)
    return int(match.group(1)) if match is not None else None


def _hits_common_exclusion(body: str) -> bool:
    import re

    from ..conductor.control_block import body_tier_c_labels

    for label in body_tier_c_labels(body):
        if label in COMMON_EXCLUSION_LABELS or label.startswith("unsure"):
            return True
    return any(re.match(_SECURITY_BASIS_RE, line, re.IGNORECASE) for line in body.splitlines())


def _post_entry(message: dict[str, Any], roster: Mapping[str, Any] | None) -> dict[str, Any]:
    author = message.get("author")
    entry: dict[str, Any] = {
        "msg_id": str(message.get("msg_id", "")),
        "author": author,
        "role": message.get("role"),
    }
    # An empty roster is "no roster" (PR #771 gate obj 1): only a non-empty roster can say an
    # author is not on it (tests/test_secretary_shadow_evaluate.py::test_empty_roster_is_no_roster).
    if roster and isinstance(author, str):
        from ..conductor.core import roster_role

        found = roster_role(roster, author)
        entry["roster_role"] = None if found is None else str(getattr(found, "value", found))
    return entry


def stop_observation(
    messages: list[dict[str, Any]] | None,
    *,
    msg_count: int | None,
    last_msg_id: str | None,
    origin_msg_id: str | None,
    origin_sha256: str | None,
    stop_msg_id: str | None,
    read_at: str | None,
    roster: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The R-stop v3 fields computed from the one re-read made after the stop (msg-13890 §1).

    Only results and ids are returned, never message text
    (``tests/test_secretary_shadow_stop_observation.py::test_no_body_fragment_in_row``).

    * ``messages is None`` (the re-read failed or timed out) → every field ``None`` with
      ``STOP_READ_FAILED``.
    * The *response* completeness (``inspected.whole_thread``) is kept apart from the *stop
      boundary* (Obj-28-1 / Obj-28-3): the boundary is the stop post when there is one, else the
      origin. ``common_exclusion_hit`` and ``posts_after_origin`` are computed over the list up
      to and including that boundary only; posts after it are counted in ``after_stop_count``
      and never inspected
      (``::test_exclusion_after_stop_does_not_count``).
    * The boundary is unknown — fields ``None``, ``BOUNDARY_UNKNOWN`` — when the origin is
      ``None`` (``origin_unavailable``) or the origin / stop post is not in the list; it is
      ``ORIGIN_CHANGED`` when the re-read origin no longer hashes to ``origin_sha256``
      (Obj-28-2; ``::test_origin_edited_is_origin_changed``), and ``ORDER_UNVERIFIED`` when the
      trailing numbers (``msg-<n>``) of the list are not strictly increasing: the server's ordering
      guarantee is not readable from this repository, so the order is checked, not assumed
      (``::test_unordered_list_is_order_unverified``).
    * ``roster`` is the conductor's roster at the stop. With one, every post with a string author
      gets ``roster_role`` (its role there, matched as the conductor routes, or ``None``); with
      ``None`` or an empty roster (no roster available) the key is left out
      (``tests/test_secretary_shadow_evaluate.py::test_record_to_verdict_case_folded_implementer``
      / ``::test_missing_roster_role_key_is_role_unknown`` / ``::test_empty_roster_is_no_roster``).
    """
    empty = dict(EMPTY_OBSERVATION)
    if messages is None:
        return {**empty, "observation_missing_reason": STOP_READ_FAILED}
    ids = [str(m.get("msg_id", "")) for m in messages]
    whole = (
        msg_count is not None
        and len(ids) == msg_count
        and bool(ids)
        and last_msg_id is not None
        and ids[-1] == last_msg_id
    )
    inspected = {
        "first_msg_id": ids[0] if ids else None,
        "last_msg_id": ids[-1] if ids else None,
        "count": len(ids),
        "whole_thread": whole,
        "msg_count": msg_count,
        "read_at": read_at,
    }
    out = {**empty, "inspected": inspected}
    numbers = [_msg_number(i) for i in ids]
    known = [n for n in numbers if n is not None]
    if len(known) != len(numbers) or any(b <= a for a, b in itertools.pairwise(known)):
        return {**out, "observation_missing_reason": ORDER_UNVERIFIED}
    if not origin_msg_id or origin_msg_id not in ids:
        return {**out, "observation_missing_reason": BOUNDARY_UNKNOWN}
    origin_at = ids.index(origin_msg_id)
    if origin_sha256 is not None:
        import hashlib

        body = str(messages[origin_at].get("content", ""))
        try:
            again = hashlib.sha256(body.encode("utf-8")).hexdigest()
        except UnicodeEncodeError:
            again = None
        if again != origin_sha256:
            return {**out, "observation_missing_reason": ORIGIN_CHANGED}
    if stop_msg_id is not None:
        if stop_msg_id not in ids or ids.index(stop_msg_id) < origin_at:
            return {**out, "observation_missing_reason": BOUNDARY_UNKNOWN}
        boundary_at = ids.index(stop_msg_id)
    else:
        boundary_at = origin_at
    upto = messages[: boundary_at + 1]
    hit_ids = [
        str(m.get("msg_id", "")) for m in upto if _hits_common_exclusion(str(m.get("content", "")))
    ]
    return {
        **out,
        "common_exclusion_hit": bool(hit_ids),
        "exclusion_hit_ids": hit_ids,
        "posts_after_origin": [
            _post_entry(m, roster) for m in messages[origin_at + 1 : boundary_at + 1]
        ],
        "after_stop_count": len(messages) - (boundary_at + 1),
    }
