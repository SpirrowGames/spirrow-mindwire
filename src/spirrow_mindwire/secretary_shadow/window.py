"""Window verdict for D-1 / D-2: was the implementer launched after the original post?

Design: Bohr msg-12853 §2 (search only after the original post), msg-12855 §1-2 (both window
ends, ``launch_attempt`` / ``launch_result``), msg-12857 §1 and §4, msg-12859 §1-2, msg-12861 §1
(``attempt_no`` / ``turn_epoch`` for D-1, D-2 reference-only until the relay path is shown to
have no retry). Einstein's go: the reply to msg-12861.

The verdict is fail-closed. A missing record is never read as "not launched"; anything this
function cannot establish from the R-turn rows and the R-stop boundary is ``undeterminable``.
Every outcome below is pinned by a test in ``tests/test_secretary_shadow_window.py``.

Only rows with ``seq <= boundary.max_seq`` in the boundary's epoch are read, so a row written
after the stop was observed never enters the verdict
(``tests/test_secretary_shadow_window.py::test_result_written_after_stop_is_ignored``).

This covers the R-turn half of D-1/D-2 (msg-12853 §2 (a)). The thread-excerpt half (b) — no
implementer post in the excerpt R-stop fixed — is read from R-stop and is not decided here.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .turn_ledger import LaunchOutcome, LedgerSnapshot, RowKind

__all__ = ["PostSource", "Verdict", "WindowVerdict", "evaluate_window"]


class PostSource(StrEnum):
    """What posted the original message: a turn's output (D-1) or a conductor relay (D-2)."""

    TURN_OUTPUT = "turn_output"
    RELAY = "relay"


class Verdict(StrEnum):
    NOT_LAUNCHED = "not_launched"
    LAUNCHED = "launched"
    UNDETERMINABLE = "undeterminable"
    REFERENCE_ONLY = "reference_only"


@dataclass(frozen=True)
class WindowVerdict:
    verdict: Verdict
    reason: str
    #: Set on ``not_launched`` when the window held only failed launches (msg-12855 §2).
    spawn_failed: bool = False


def _undet(reason: str) -> WindowVerdict:
    return WindowVerdict(Verdict.UNDETERMINABLE, reason)


def _seq(row: dict[str, Any]) -> int:
    value = row["seq"]
    assert isinstance(value, int)
    return value


def evaluate_window(
    rows: Iterable[dict[str, Any]],
    *,
    project: str,
    thread: str,
    origin_msg_id: str,
    source: PostSource,
    boundary: LedgerSnapshot,
    implementer_role: str = "implementer",
    relay_retry_free: bool = False,
) -> WindowVerdict:
    """Decide whether the implementer was launched between the original post and the stop.

    ``relay_retry_free`` is true only once the relay post path has been shown, in code and by a
    test, to never retry (msg-12861 §1, D-2 fix_cut). Until then a D-2 window is
    ``reference_only`` even when every row is in place.
    """
    epoch = boundary.epoch
    in_epoch = [r for r in rows if r.get("epoch") == epoch and isinstance(r.get("seq"), int)]
    visible = [r for r in in_epoch if _seq(r) <= boundary.max_seq]

    def same_thread(r: dict[str, Any]) -> bool:
        return r.get("project") == project and r.get("thread") == thread

    # 1. Exactly one post_done for the original message.
    dones = [
        r
        for r in visible
        if r.get("kind") == RowKind.POST_DONE
        and same_thread(r)
        and r.get("msg_id") == origin_msg_id
    ]
    if len(dones) != 1:
        return _undet(f"post_done_count={len(dones)}")
    done = dones[0]

    # 2. Its post_begin, found by post_attempt_id = [epoch, seq].
    attempt_id = done.get("post_attempt_id")
    if (
        not isinstance(attempt_id, list)
        or len(attempt_id) != 2
        or not isinstance(attempt_id[1], int)
    ):
        return _undet("post_attempt_id_malformed")
    if attempt_id[0] != epoch:
        return _undet("epoch_mismatch")
    begins = [
        r
        for r in visible
        if r.get("kind") == RowKind.POST_BEGIN and _seq(r) == attempt_id[1] and same_thread(r)
    ]
    if len(begins) != 1:
        return _undet("post_begin_missing")
    begin = begins[0]
    begin_seq = _seq(begin)
    done_seq = _seq(done)
    if done_seq < begin_seq:
        return _undet("post_done_before_post_begin")

    # 3. One attempt per logical post; D-1 attempt_no / turn_epoch / launch row; D-2 path.
    if source is PostSource.TURN_OUTPUT:
        turn_id = begin.get("turn_id")
        if not isinstance(turn_id, str) or not turn_id:
            return _undet("turn_id_missing")
        siblings = [
            r
            for r in in_epoch
            if r.get("kind") == RowKind.POST_BEGIN
            and same_thread(r)
            and r.get("turn_id") == turn_id
        ]
        if len(siblings) > 1:
            return _undet("post_retried")
        attempt_no = done.get("attempt_no")
        if not isinstance(attempt_no, int) or isinstance(attempt_no, bool):
            return _undet("attempt_no_missing")
        if attempt_no != 1:
            return _undet("post_retried")
        if done.get("turn_epoch") != epoch:
            return _undet("turn_epoch_mismatch")
        launched_turn = [
            r
            for r in in_epoch
            if r.get("kind") == RowKind.LAUNCH_ATTEMPT and r.get("turn_id") == turn_id
        ]
        if not launched_turn:
            return _undet("turn_launch_row_missing")
    else:
        target = begin.get("relay_target")
        if not isinstance(target, str) or not target:
            return _undet("relay_target_missing")
        siblings = [
            r
            for r in in_epoch
            if r.get("kind") == RowKind.POST_BEGIN
            and same_thread(r)
            and r.get("relay_target") == target
        ]
        if len(siblings) > 1:
            return _undet("post_retried")

    # 4. Completeness from post_begin to the stop boundary (msg-12855 §1).
    if boundary.unwritten_pending:
        return _undet("unwritten_pending")
    present = {_seq(r) for r in visible}
    if any(s not in present for s in range(begin_seq, boundary.max_seq + 1)):
        return _undet("seq_hole")

    def is_impl_launch_row(r: dict[str, Any]) -> bool:
        return (
            r.get("kind") in (RowKind.LAUNCH_ATTEMPT, RowKind.LAUNCH_RESULT)
            and same_thread(r)
            and r.get("role") == implementer_role
        )

    # 5. Uncertain zone [post_begin, post_done]: any implementer launch row -> undeterminable.
    if any(is_impl_launch_row(r) and begin_seq <= _seq(r) <= done_seq for r in visible):
        return _undet("launch_in_uncertain_zone")

    # 6. After zone (post_done, max_seq].
    after = [r for r in visible if _seq(r) > done_seq and is_impl_launch_row(r)]
    attempts = {r.get("turn_id") for r in after if r.get("kind") == RowKind.LAUNCH_ATTEMPT}
    results: dict[Any, list[str]] = {}
    for r in after:
        if r.get("kind") == RowKind.LAUNCH_RESULT:
            results.setdefault(r.get("turn_id"), []).append(str(r.get("outcome")))
    if any(LaunchOutcome.OK in outs for outs in results.values()):
        return WindowVerdict(Verdict.LAUNCHED, "launch_ok")
    if any(tid not in attempts for tid in results):
        return _undet("result_without_attempt")
    if any(tid not in results for tid in attempts):
        return _undet("attempt_without_result")
    if any(o != LaunchOutcome.FAILED for outs in results.values() for o in outs):
        return _undet("launch_outcome_unknown")

    if source is PostSource.RELAY and not relay_retry_free:
        return WindowVerdict(Verdict.REFERENCE_ONLY, "relay_path_not_shown_retry_free")
    return WindowVerdict(Verdict.NOT_LAUNCHED, "no_launch", spawn_failed=bool(attempts))
