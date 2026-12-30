"""Window verdict for D-1 / D-2: was the implementer launched after the original post?

Design: Bohr msg-12853 §2 (search only after the original post), msg-12855 §1-2 (both window
ends, ``launch_attempt`` / ``launch_result``), msg-12857 §1 and §4, msg-12859 §1-2, msg-12861 §1
(``attempt_no`` / ``turn_epoch`` for D-1, D-2 reference-only until the relay path is shown to
have no retry). Einstein's go: the reply to msg-12861.

The verdict is fail-closed. A missing record is never read as "not launched"; anything this
function cannot establish from the R-turn rows and the R-stop boundary is ``undeterminable``.
Every outcome below is pinned by a test in ``tests/test_secretary_shadow_window.py``.

Only rows with ``seq <= boundary.max_seq`` in the boundary's epoch are read — by every lookup,
including the retry and originating-launch checks — so a row written after the stop was observed
never changes the verdict
(``tests/test_secretary_shadow_window.py::test_result_written_after_stop_is_ignored``,
``tests/test_secretary_shadow_window.py::test_post_stop_sibling_post_begin_does_not_change_verdict``,
``tests/test_secretary_shadow_window.py::test_post_stop_origin_launch_does_not_satisfy_origin``).

Rows of other epochs (other conductor processes, msg-13061 §1) are read in file order, which the
cross-process append lock makes one order for all writers (msg-13409 §3.1). Every role turn is
launched only after its ``launch_attempt`` row was saved (msg-13432 §1, msg-13435 §1), so a role
turn of another epoch always leaves that row; three rules turn its presence into
``undeterminable`` (msg-13409 §3.2, msg-13432 §3, msg-13435 §2):

* ``launch_gate_v_missing`` — a row of any epoch anywhere in the file lacks a supported
  ``launch_gate_v``: its writer did not follow the save-before-launch rule, so its launches may
  have left no row at all, and a row after the window's last row may still precede the stop
  snapshot
  (``tests/test_secretary_shadow_window.py::test_row_without_launch_gate_v_before_window_is_undeterminable``,
  ``tests/test_secretary_shadow_window.py::test_row_without_launch_gate_v_after_window_is_undeterminable``).
* ``cross_epoch_overlap`` (a) — another epoch's ``launch_attempt`` for this thread lies between
  the window's first and last rows in file order
  (``tests/test_secretary_shadow_window.py::test_other_epoch_attempt_inside_window_is_undeterminable``).
* ``cross_epoch_open_attempt`` (b) — another epoch's ``launch_attempt`` for this thread lies
  before the window's last row and its ``launch_result`` is not in the file before the window's
  first row
  (``tests/test_secretary_shadow_window.py::test_other_epoch_open_attempt_before_window_is_undeterminable``).

Only ``launch_attempt`` rows are counted for (a) and (b); the PR gate's review is not a role turn
and writes no launch row (msg-13435 §2).

This covers the R-turn half of D-1/D-2 (msg-12853 §2 (a)). The thread-excerpt half (b) — no
implementer post in the excerpt R-stop fixed — is read from R-stop and is not decided here.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from .turn_ledger import LAUNCH_GATE_V, LaunchOutcome, LedgerSnapshot, RowKind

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


def _is_str(value: Any) -> bool:
    return isinstance(value, str) and bool(value)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _row_well_formed(r: dict[str, Any]) -> bool:
    """A row of a known kind carrying the identity fields that kind is written with."""
    kind = r.get("kind")
    if kind in (RowKind.LAUNCH_ATTEMPT, RowKind.LAUNCH_RESULT):
        if not all(_is_str(r.get(k)) for k in ("project", "thread", "turn_id", "role")):
            return False
        if kind == RowKind.LAUNCH_RESULT:
            return r.get("outcome") in (LaunchOutcome.OK, LaunchOutcome.FAILED)
        return True
    if kind == RowKind.POST_BEGIN:
        if not all(_is_str(r.get(k)) for k in ("project", "thread", "post_kind")):
            return False
        return _is_str(r.get("turn_id")) != _is_str(r.get("relay_target"))
    if kind == RowKind.POST_DONE:
        attempt_id = r.get("post_attempt_id")
        return (
            all(_is_str(r.get(k)) for k in ("project", "thread", "msg_id"))
            and isinstance(attempt_id, list)
            and len(attempt_id) == 2
            and _is_int(attempt_id[1])
        )
    if kind == RowKind.GAP:
        ranges = r.get("lost_seq_ranges")
        return isinstance(ranges, list) and all(
            isinstance(x, list) and len(x) == 2 and all(_is_int(v) for v in x) for x in ranges
        )
    return False


def _cross_epoch(
    all_rows: list[dict[str, Any]], *, epoch: str, begin: dict[str, Any], last_seq: int
) -> str | None:
    """The reason another epoch's rows make the window undeterminable, or ``None``."""
    first_idx = next((i for i, r in enumerate(all_rows) if r is begin), None)
    last_idx = next(
        (
            i
            for i, r in enumerate(all_rows)
            if r.get("epoch") == epoch and _is_int(r.get("seq")) and r.get("seq") == last_seq
        ),
        None,
    )
    if first_idx is None or last_idx is None or last_idx < first_idx:
        return "window_position_unknown"
    project, thread = begin.get("project"), begin.get("thread")
    open_attempts: dict[tuple[str, str], Any] = {}  # (epoch, turn_id) -> attempt's role
    for i, r in enumerate(all_rows):
        # Throughout the file, not only up to the window's last row: the stop snapshot names
        # A's last row only, so a trailing row from a writer that does not follow
        # save-before-launch may precede the snapshot (PR #743 round 2 Obj-1).
        if not _launch_gate_v_ok(r.get("launch_gate_v")):
            return "launch_gate_v_missing"
        if r.get("epoch") == epoch:
            continue
        if r.get("project") != project or r.get("thread") != thread:
            continue
        kind = r.get("kind")
        if kind not in (RowKind.LAUNCH_ATTEMPT, RowKind.LAUNCH_RESULT):
            continue
        # A foreign launch row is evidence only once it is well formed (PR #743 Obj-3):
        # a malformed one can neither be keyed nor close an attempt, so it is undeterminable.
        if not (_is_str(r.get("epoch")) and _row_well_formed(r)):
            return "cross_epoch_malformed_row"
        key = (r["epoch"], r["turn_id"])
        if kind == RowKind.LAUNCH_ATTEMPT:
            # Anywhere after the window began, including after its last row: the stop
            # snapshot names A's last row only, not where B stood when it was taken, so a
            # trailing foreign attempt may precede the snapshot (PR #743 Obj-1, fix_cut).
            if i > first_idx:
                return "cross_epoch_overlap"
            if key in open_attempts:
                # A second attempt on a key still open would overwrite the role a result
                # is matched against, so it is contradictory evidence (PR #743 round 3 Obj-1).
                return "cross_epoch_malformed_row"
            open_attempts[key] = r.get("role")
        elif i < first_idx and key in open_attempts and open_attempts[key] == r.get("role"):
            # A result closes an attempt only for the same role; a contradictory pair
            # leaves it open (PR #743 round 2 Obj-2).
            open_attempts.pop(key, None)
    if open_attempts:
        return "cross_epoch_open_attempt"
    return None


def _launch_gate_v_ok(v: Any) -> bool:
    """Only the version this module understands counts (PR #743 Obj-5): an int, not a bool."""
    return isinstance(v, int) and not isinstance(v, bool) and v == LAUNCH_GATE_V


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
    all_rows = list(rows)  # file order
    # The one collection every lookup below reads: this epoch, at or below the stop boundary.
    visible = [
        r
        for r in all_rows
        if r.get("epoch") == epoch and _is_int(r.get("seq")) and _seq(r) <= boundary.max_seq
    ]
    seqs = [_seq(r) for r in visible]
    if len(seqs) != len(set(seqs)):
        return _undet("duplicate_seq")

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
    if not isinstance(attempt_id, list) or len(attempt_id) != 2 or not _is_int(attempt_id[1]):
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
        if not _is_str(turn_id):
            return _undet("turn_id_missing")
        siblings = [
            r
            for r in visible
            if r.get("kind") == RowKind.POST_BEGIN
            and same_thread(r)
            and r.get("turn_id") == turn_id
        ]
        if len(siblings) > 1:
            return _undet("post_retried")
        attempt_no = done.get("attempt_no")
        if not _is_int(attempt_no):
            return _undet("attempt_no_missing")
        if attempt_no != 1:
            return _undet("post_retried")
        if done.get("turn_epoch") != epoch:
            return _undet("turn_epoch_mismatch")
        # The originating turn was launched in this thread before it began to post.
        launched_turn = [
            r
            for r in visible
            if r.get("kind") == RowKind.LAUNCH_ATTEMPT
            and same_thread(r)
            and r.get("turn_id") == turn_id
            and _seq(r) < begin_seq
            and _row_well_formed(r)  # PR #719 round 2 Obj-2-2: malformed origin evidence is none
        ]
        if not launched_turn:
            return _undet("turn_launch_row_missing")
    else:
        target = begin.get("relay_target")
        if not _is_str(target):
            return _undet("relay_target_missing")
        siblings = [
            r
            for r in visible
            if r.get("kind") == RowKind.POST_BEGIN
            and same_thread(r)
            and r.get("relay_target") == target
        ]
        if len(siblings) > 1:
            return _undet("post_retried")

    # 4. Completeness from post_begin to the stop boundary (msg-12855 §1): every seq present,
    #    each held by a row of a known kind with its identity fields. A row whose content cannot
    #    be read cannot rule a launch out.
    if boundary.unwritten_pending:
        return _undet("unwritten_pending")
    by_seq = {_seq(r): r for r in visible}
    for s in range(begin_seq, boundary.max_seq + 1):
        row = by_seq.get(s)
        if row is None:
            return _undet("seq_hole")
        if not _row_well_formed(row):
            return _undet("malformed_row")

    overlap = _cross_epoch(all_rows, epoch=epoch, begin=begin, last_seq=boundary.max_seq)
    if overlap is not None:
        return _undet(overlap)

    def is_impl_launch_row(r: dict[str, Any]) -> bool:
        return (
            r.get("kind") in (RowKind.LAUNCH_ATTEMPT, RowKind.LAUNCH_RESULT)
            and same_thread(r)
            and r.get("role") == implementer_role
        )

    # 5. Uncertain zone [post_begin, post_done]: any implementer launch row -> undeterminable.
    if any(is_impl_launch_row(r) and begin_seq <= _seq(r) <= done_seq for r in visible):
        return _undet("launch_in_uncertain_zone")

    # 6. After zone (post_done, max_seq]. Per turn_id, the rows in seq order must be
    #    attempt, result, attempt, result, ... A result counts only when the attempt directly
    #    before it (for that turn_id) is also in the after zone; an orphan result, a repeated
    #    attempt, or a trailing attempt leaves the turn unresolved. An unresolved turn supplies
    #    no affirmative evidence at all: with no attempt id on the rows, an ``ok`` result in it
    #    cannot be tied to one attempt (PR #719 round 2 Obj-2-1). Only another, fully paired
    #    turn can still establish LAUNCHED.
    #    The pairing state of a turn does not start at post_done: a visible attempt of the same
    #    turn_id before post_begin that has no result before post_begin is still outstanding, and
    #    an after-zone result may belong to it, so that turn starts unresolved (round 3 Obj-3-1).
    #    The pre-window history is held to the same strict alternation as the after zone: two
    #    attempts without a result between them, or a result with no attempt directly before it,
    #    leave the turn unresolved for good — one later result cannot clear more than one attempt
    #    (round 4 Obj-4-1). Pre-window launch rows of that turn_id that are malformed or carry
    #    another role make the turn unresolved too, since they cannot be paired.
    #    Pre-window rows are grouped by turn_id once, not rescanned per turn (round 4 Obj-4-2).
    pre_by_turn: dict[str, list[dict[str, Any]]] = {}
    for r in sorted(visible, key=_seq):
        if (
            r.get("kind") in (RowKind.LAUNCH_ATTEMPT, RowKind.LAUNCH_RESULT)
            and same_thread(r)
            and _seq(r) < begin_seq
        ):
            pre_by_turn.setdefault(str(r.get("turn_id")), []).append(r)

    def pre_window_unresolved(turn_id: str) -> bool:
        pending = False
        for r in pre_by_turn.get(turn_id, ()):
            if not _row_well_formed(r) or r.get("role") != implementer_role:
                return True
            if r.get("kind") == RowKind.LAUNCH_ATTEMPT:
                if pending:
                    return True  # two attempts, no result between: ambiguity never clears
                pending = True
            else:
                if not pending:
                    return True  # a result with no attempt directly before it
                pending = False
        return pending

    after = sorted((r for r in visible if _seq(r) > done_seq and is_impl_launch_row(r)), key=_seq)
    # The pairing above relies on the pre-window history being complete: a lost or unreadable
    # row before post_begin may be an attempt of any after-zone turn_id, and its result may be
    # the after-zone ``ok`` / ``failed``. Neither a gap row (seq ranges only) nor an unreadable
    # row names a turn, so the hole cannot be narrowed to one turn and every after-zone turn is
    # unresolved: with after-zone launch rows present the window is undeterminable, never
    # LAUNCHED and never NOT_LAUNCHED/spawn_failed (PR #719 round 5 Obj-5-1, fix_cut for an
    # unnarrowable range per msg-12937). Pinned in ``tests/test_secretary_shadow_window.py`` by
    # ``test_lost_pre_window_attempt_then_after_ok_is_undeterminable`` and
    # ``test_lost_pre_window_attempt_then_after_failed_is_undeterminable``.
    if after:
        for s in range(0, begin_seq):
            row = by_seq.get(s)
            if row is None:
                return _undet("pre_window_seq_hole")
            if not _row_well_formed(row):
                return _undet("pre_window_malformed_row")
    by_turn: dict[str, list[dict[str, Any]]] = {}
    for r in after:
        by_turn.setdefault(str(r.get("turn_id")), []).append(r)
    ok_pair = False
    unresolved = False
    failed_pairs = 0
    for tid, turn_rows in by_turn.items():
        pending = False
        turn_unresolved = pre_window_unresolved(tid)
        turn_ok = False
        turn_failed = 0
        for r in turn_rows:
            if r.get("kind") == RowKind.LAUNCH_ATTEMPT:
                if pending:
                    turn_unresolved = True  # an earlier attempt never got its result
                pending = True
            else:
                if not pending:
                    turn_unresolved = True  # a result with no attempt before it in the after zone
                    continue
                pending = False
                if r.get("outcome") == LaunchOutcome.OK:
                    turn_ok = True
                else:
                    turn_failed += 1
        if pending:
            turn_unresolved = True
        if turn_unresolved:
            unresolved = True
            continue
        ok_pair = ok_pair or turn_ok
        failed_pairs += turn_failed
    if ok_pair:
        return WindowVerdict(Verdict.LAUNCHED, "launch_ok")
    if unresolved:
        return _undet("launch_unpaired")

    if source is PostSource.RELAY and not relay_retry_free:
        return WindowVerdict(Verdict.REFERENCE_ONLY, "relay_path_not_shown_retry_free")
    return WindowVerdict(Verdict.NOT_LAUNCHED, "no_launch", spawn_failed=failed_pairs > 0)
