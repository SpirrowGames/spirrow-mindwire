"""D-1/D-2 window verdict (T-secretary-guard-carveout stage S, Bohr msg-12853 … msg-12861)."""

from __future__ import annotations

import json
from typing import Any

import pytest

from spirrow_mindwire.secretary_shadow.turn_ledger import (
    LaunchOutcome,
    LedgerSnapshot,
    PostAttempt,
    TurnLedger,
)
from spirrow_mindwire.secretary_shadow.window import (
    PostSource,
    Verdict,
    evaluate_window,
)

P, T = "proj", "thr"
ORIGIN = "msg-origin"


class Rec:
    """A ledger whose rows land in a list, with failure injection."""

    def __init__(self, epoch: str = "E") -> None:
        self.lines: list[str] = []
        self.fail_next = 0
        self.led = TurnLedger(writer=self._write, epoch=epoch)

    def _write(self, line: str) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise OSError("x")
        self.lines.append(line)

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(x) for x in self.lines]

    def launch(
        self, turn_id: str, role: str, outcome: LaunchOutcome | None, thread: str = T
    ) -> None:
        self.led.launch_attempt(project=P, thread=thread, turn_id=turn_id, role=role)
        if outcome is not None:
            self.led.launch_result(
                project=P, thread=thread, turn_id=turn_id, role=role, outcome=outcome
            )

    def naysayer_post(self, turn_id: str = "N1", msg_id: str = ORIGIN) -> PostAttempt:
        a = self.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id=turn_id)
        self.led.post_done(a, project=P, thread=T, msg_id=msg_id, turn_epoch=self.led.epoch)
        return a

    def go(self) -> None:
        """The naysayer turn that posts the original go."""
        self.launch("N1", "naysayer", LaunchOutcome.OK)
        self.naysayer_post()

    def eval(self, source: PostSource = PostSource.TURN_OUTPUT, **kw: Any) -> Any:
        return evaluate_window(
            self.rows,
            project=P,
            thread=T,
            origin_msg_id=ORIGIN,
            source=source,
            boundary=kw.pop("boundary", self.led.snapshot()),
            **kw,
        )


# -- D-1 normal and after-zone launches ---------------------------------------------------


def test_d1_no_launch_after_go_is_not_launched() -> None:
    r = Rec()
    r.go()
    v = r.eval()
    assert v.verdict is Verdict.NOT_LAUNCHED
    assert v.spawn_failed is False


def test_d1_implementer_ok_after_go_is_launched() -> None:
    r = Rec()
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.LAUNCHED


def test_failed_only_is_not_launched_with_spawn_failed() -> None:
    r = Rec()
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    v = r.eval()
    assert v.verdict is Verdict.NOT_LAUNCHED
    assert v.spawn_failed is True


def test_failed_then_ok_is_launched() -> None:
    r = Rec()
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    r.launch("I2", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.LAUNCHED


def test_unknown_then_failed_is_undeterminable() -> None:
    r = Rec()
    r.go()
    r.launch("I1", "implementer", None)
    r.launch("I2", "implementer", LaunchOutcome.FAILED)
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"


def test_result_written_after_stop_is_ignored() -> None:
    r = Rec()
    r.go()
    r.launch("I1", "implementer", None)
    boundary = r.led.snapshot()
    r.led.launch_result(
        project=P, thread=T, turn_id="I1", role="implementer", outcome=LaunchOutcome.OK
    )
    v = r.eval(boundary=boundary)
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"


def test_other_role_launch_is_not_counted() -> None:
    r = Rec()
    r.go()
    r.launch("X1", "proposer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.NOT_LAUNCHED


def test_other_thread_implementer_launch_is_not_counted() -> None:
    r = Rec()
    r.go()
    r.launch("I9", "implementer", LaunchOutcome.OK, thread="other")
    assert r.eval().verdict is Verdict.NOT_LAUNCHED


def test_earlier_implementer_launch_does_not_block() -> None:
    r = Rec()
    r.launch("I0", "implementer", LaunchOutcome.OK)
    r.go()
    assert r.eval().verdict is Verdict.NOT_LAUNCHED


# -- uncertain zone [post_begin, post_done] -----------------------------------------------


def test_launch_between_post_begin_and_post_done_is_undeterminable() -> None:
    r = Rec()
    r.launch("N1", "naysayer", LaunchOutcome.OK)
    a = r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
    r.launch("I1", "implementer", LaunchOutcome.OK)
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch="E")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_in_uncertain_zone"


# -- completeness --------------------------------------------------------------------------


def test_last_launch_row_unwritten_before_gap_is_undeterminable() -> None:
    r = Rec()
    r.go()
    r.fail_next = 1
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "unwritten_pending"


def test_hole_stays_undeterminable_after_gap_written() -> None:
    r = Rec()
    r.go()
    r.fail_next = 1
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    r.led.launch_attempt(project=P, thread=T, turn_id="Z", role="proposer")  # writes the gap
    assert r.led.snapshot().unwritten_pending is False
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "seq_hole"


def test_restart_before_new_epoch_row_is_undeterminable() -> None:
    r = Rec()
    r.go()
    restarted = LedgerSnapshot(epoch="E2", max_seq=-1, unwritten_pending=False)
    v = r.eval(boundary=restarted)
    assert v.verdict is Verdict.UNDETERMINABLE


def test_two_post_done_for_origin_is_undeterminable() -> None:
    r = Rec()
    r.launch("N1", "naysayer", LaunchOutcome.OK)
    r.naysayer_post()
    r.naysayer_post(turn_id="N2")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "post_done_count=2"


def test_post_done_without_its_post_begin_is_undeterminable() -> None:
    r = Rec()
    r.launch("N1", "naysayer", LaunchOutcome.OK)
    r.fail_next = 1
    a = r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch="E")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "post_begin_missing"


# -- retries (Obj-9-2, Obj-10-1) -----------------------------------------------------------


def test_two_post_begins_for_same_turn_is_undeterminable() -> None:
    r = Rec()
    r.launch("N1", "naysayer", LaunchOutcome.OK)
    r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
    r.launch("I1", "implementer", LaunchOutcome.OK)
    a = r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch="E")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "post_retried"


def test_lost_first_post_begin_then_retry_is_undeterminable() -> None:
    """Einstein msg-12860 Obj-10-1 counterexample: only the retry's rows survive."""
    r = Rec()
    r.launch("N1", "naysayer", LaunchOutcome.OK)
    r.fail_next = 1
    r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")  # lost
    r.launch("I1", "implementer", LaunchOutcome.OK)  # writes gap first, clears pending
    a = r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch="E")
    assert r.led.snapshot().unwritten_pending is False
    assert len([x for x in r.rows if x["kind"] == "post_begin"]) == 1
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "post_retried"


def test_attempt_no_missing_is_undeterminable() -> None:
    r = Rec()
    r.go()
    rows = r.rows
    for row in rows:
        row.pop("attempt_no", None)
    v = evaluate_window(
        rows, project=P, thread=T, origin_msg_id=ORIGIN,
        source=PostSource.TURN_OUTPUT, boundary=r.led.snapshot(),
    )  # fmt: skip
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "attempt_no_missing"


def test_turn_epoch_mismatch_is_undeterminable() -> None:
    r = Rec()
    r.launch("N1", "naysayer", LaunchOutcome.OK)
    a = r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch="OLD")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "turn_epoch_mismatch"


def test_missing_turn_launch_row_is_undeterminable() -> None:
    r = Rec()
    r.naysayer_post()
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "turn_launch_row_missing"


# -- D-2 relay -----------------------------------------------------------------------------


def _relay(r: Rec, target: str = "Heisenberg") -> None:
    a = r.led.post_begin(project=P, thread=T, post_kind="relay", relay_target=target)
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN)


def test_relay_complete_rows_are_reference_only_until_path_shown() -> None:
    r = Rec()
    _relay(r)
    v = r.eval(source=PostSource.RELAY)
    assert v.verdict is Verdict.REFERENCE_ONLY


def test_relay_with_retry_free_path_is_not_launched() -> None:
    r = Rec()
    _relay(r)
    assert r.eval(source=PostSource.RELAY, relay_retry_free=True).verdict is Verdict.NOT_LAUNCHED


def test_relay_two_post_begins_is_undeterminable() -> None:
    r = Rec()
    r.led.post_begin(project=P, thread=T, post_kind="relay", relay_target="Heisenberg")
    _relay(r)
    v = r.eval(source=PostSource.RELAY, relay_retry_free=True)
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "post_retried"


def test_relay_launch_after_is_launched() -> None:
    r = Rec()
    _relay(r)
    r.launch("I1", "implementer", LaunchOutcome.OK)
    assert r.eval(source=PostSource.RELAY).verdict is Verdict.LAUNCHED


# -- PR #719 review round 1 ----------------------------------------------------------------


def _eval_rows(rows: list[dict[str, Any]], boundary: LedgerSnapshot, **kw: Any) -> Any:
    return evaluate_window(
        rows,
        project=P,
        thread=T,
        origin_msg_id=ORIGIN,
        source=kw.pop("source", PostSource.TURN_OUTPUT),
        boundary=boundary,
        **kw,
    )


def test_post_stop_sibling_post_begin_does_not_change_verdict() -> None:
    """Finding 1: a post_begin written after the stop never reaches the retry check."""
    r = Rec()
    r.go()
    boundary = r.led.snapshot()
    before = r.eval(boundary=boundary)
    r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
    after = r.eval(boundary=boundary)
    assert before.verdict is Verdict.NOT_LAUNCHED
    assert after == before


def test_post_stop_relay_sibling_does_not_change_verdict() -> None:
    r = Rec()
    _relay(r)
    boundary = r.led.snapshot()
    r.led.post_begin(project=P, thread=T, post_kind="relay", relay_target="Heisenberg")
    v = r.eval(source=PostSource.RELAY, relay_retry_free=True, boundary=boundary)
    assert v.verdict is Verdict.NOT_LAUNCHED


def test_post_stop_origin_launch_does_not_satisfy_origin() -> None:
    """Finding 1: the originating launch must be visible at the stop."""
    r = Rec()
    r.naysayer_post()
    boundary = r.led.snapshot()
    r.led.launch_attempt(project=P, thread=T, turn_id="N1", role="naysayer")
    v = r.eval(boundary=boundary)
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "turn_launch_row_missing"


def test_origin_launch_in_other_thread_does_not_count() -> None:
    """Finding 2: the originating launch must be in this thread."""
    r = Rec()
    r.launch("N1", "naysayer", LaunchOutcome.OK, thread="other")
    r.naysayer_post()
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "turn_launch_row_missing"


def test_origin_launch_after_post_does_not_count() -> None:
    """Finding 2: the originating launch must precede its post_begin."""
    r = Rec()
    r.naysayer_post()
    r.led.launch_attempt(project=P, thread=T, turn_id="N1", role="naysayer")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "turn_launch_row_missing"


def test_orphan_ok_result_is_not_launched_proof() -> None:
    """Finding 3: an ok result with no after-zone attempt is not proof of a launch."""
    r = Rec()
    r.go()
    r.led.launch_result(
        project=P, thread=T, turn_id="I1", role="implementer", outcome=LaunchOutcome.OK
    )
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"


def test_attempt_before_post_with_ok_result_after_is_undeterminable() -> None:
    """Finding 3: the attempt precedes post_begin, the ok result follows post_done."""
    r = Rec()
    r.launch("N1", "naysayer", LaunchOutcome.OK)
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    r.naysayer_post()
    r.led.launch_result(
        project=P, thread=T, turn_id="I1", role="implementer", outcome=LaunchOutcome.OK
    )
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"


def test_valid_ok_pair_still_launched_beside_orphan() -> None:
    """Finding 3: an independently valid ok pair keeps LAUNCHED."""
    r = Rec()
    r.go()
    r.led.launch_result(
        project=P, thread=T, turn_id="I0", role="implementer", outcome=LaunchOutcome.FAILED
    )
    r.launch("I1", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.LAUNCHED


def test_consecutive_attempts_then_ok_is_undeterminable() -> None:
    """Round 2 Obj-2-1: attempt, attempt, ok on one turn_id cannot tie the ok to an attempt."""
    r = Rec()
    r.go()
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    r.led.launch_result(
        project=P, thread=T, turn_id="I1", role="implementer", outcome=LaunchOutcome.OK
    )
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"


def test_ambiguous_turn_beside_valid_ok_turn_is_launched() -> None:
    """Round 2 Obj-2-1: an independent, fully paired ok turn still establishes LAUNCHED."""
    r = Rec()
    r.go()
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    r.launch("I2", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.LAUNCHED


def test_outstanding_pre_window_attempt_then_attempt_ok_is_undeterminable() -> None:
    """Round 3 Obj-3-1: I1 attempted before the post with no result yet, then attempt + ok after
    post_done. The ok may belong to the earlier attempt."""
    r = Rec()
    r.launch("I1", "implementer", None)
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"


def test_outstanding_pre_window_attempt_beside_valid_ok_turn_is_launched() -> None:
    """Round 3 Obj-3-1: an independent, fully paired ok turn still establishes LAUNCHED."""
    r = Rec()
    r.launch("I1", "implementer", None)
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    r.launch("I2", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.LAUNCHED


def test_resolved_pre_window_pair_then_after_pair_is_launched() -> None:
    """Round 3 Obj-3-1: a pre-window attempt that already has its result is not outstanding."""
    r = Rec()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.LAUNCHED


def test_two_pre_window_attempts_one_result_then_ok_is_undeterminable() -> None:
    """Round 4 Obj-4-1: attempt, attempt, failed before the post leaves one attempt outstanding;
    a single result cannot clear both, so the after-zone ok may belong to it."""
    r = Rec()
    r.launch("I1", "implementer", None)
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"


def test_two_pre_window_attempts_one_result_then_failed_is_undeterminable() -> None:
    """Round 4 Obj-4-1: the same history ending in failed is no NOT_LAUNCHED/spawn_failed."""
    r = Rec()
    r.launch("I1", "implementer", None)
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"
    assert v.spawn_failed is False


def test_pre_window_orphan_result_then_after_ok_is_undeterminable() -> None:
    """Round 4 Obj-4-1: a pre-window result with no attempt directly before it is unpairable."""
    r = Rec()
    r.led.launch_result(
        project=P, thread=T, turn_id="I1", role="implementer", outcome=LaunchOutcome.FAILED
    )
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.UNDETERMINABLE


def test_two_pre_window_attempts_one_result_beside_valid_ok_turn_is_launched() -> None:
    """Round 4 Obj-4-1: an independent, fully paired ok turn still establishes LAUNCHED."""
    r = Rec()
    r.launch("I1", "implementer", None)
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    r.launch("I2", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.LAUNCHED


def test_malformed_pre_window_row_of_after_turn_is_undeterminable() -> None:
    """Round 3 Obj-3-1: a pre-window launch row of the same turn_id that cannot be paired
    (missing role) leaves the after-zone turn unresolved."""
    r = Rec()
    r.launch("I1", "implementer", None)
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    rows = r.rows
    assert rows[0]["turn_id"] == "I1" and rows[0]["kind"] == "launch_attempt"
    rows[0].pop("role")
    v = _eval_rows(rows, r.led.snapshot())
    assert v.verdict is Verdict.UNDETERMINABLE


def test_origin_launch_missing_role_is_undeterminable() -> None:
    """Round 2 Obj-2-2: a malformed originating launch_attempt is no origin evidence."""
    r = Rec()
    r.go()
    rows = r.rows
    assert rows[0]["kind"] == "launch_attempt" and rows[0]["turn_id"] == "N1"
    rows[0].pop("role")
    v = _eval_rows(rows, r.led.snapshot())
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "turn_launch_row_missing"


def test_repeated_attempt_same_turn_unresolved_is_undeterminable() -> None:
    """Finding 4 / round 2 Obj-2-1: attempt, failed, attempt (no result) for one turn_id."""
    r = Rec()
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"
    # round 2 Obj-2-1 / round 3 advisory: the failed pair of an unresolved turn is no spawn_failed
    assert v.spawn_failed is False


def test_failed_result_before_its_attempt_is_undeterminable() -> None:
    """Finding 4: a failed result preceding its only attempt."""
    r = Rec()
    r.go()
    r.led.launch_result(
        project=P, thread=T, turn_id="I1", role="implementer", outcome=LaunchOutcome.FAILED
    )
    r.led.launch_attempt(project=P, thread=T, turn_id="I1", role="implementer")
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "launch_unpaired"


def test_same_turn_failed_then_ok_pairs_is_launched() -> None:
    r = Rec()
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    r.launch("I1", "implementer", LaunchOutcome.OK)
    assert r.eval().verdict is Verdict.LAUNCHED


def test_same_turn_two_failed_pairs_is_not_launched() -> None:
    r = Rec()
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    v = r.eval()
    assert v.verdict is Verdict.NOT_LAUNCHED
    assert v.spawn_failed is True


def test_content_free_row_in_window_is_undeterminable() -> None:
    """Finding 5: an epoch/seq-only row cannot rule a launch out."""
    r = Rec()
    r.go()
    rows = r.rows
    rows.append({"epoch": "E", "seq": len(rows)})
    boundary = LedgerSnapshot(epoch="E", max_seq=len(rows) - 1, unwritten_pending=False)
    v = _eval_rows(rows, boundary)
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "malformed_row"


def test_duplicate_seq_is_undeterminable() -> None:
    """Finding 5: two rows claiming one seq."""
    r = Rec()
    r.go()
    r.led.launch_attempt(project=P, thread=T, turn_id="X1", role="proposer")
    rows = r.rows
    dup = dict(rows[-1])
    dup.update(kind="launch_attempt", role="implementer", turn_id="I1")
    rows.append(dup)
    v = _eval_rows(rows, r.led.snapshot())
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "duplicate_seq"


def test_launch_row_missing_role_is_undeterminable() -> None:
    """Finding 5: a launch row without its role is not silently filtered out."""
    r = Rec()
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    rows = r.rows
    for row in rows:
        if row.get("turn_id") == "I1":
            row.pop("role")
    v = _eval_rows(rows, r.led.snapshot())
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "malformed_row"


def test_unknown_launch_outcome_is_undeterminable() -> None:
    r = Rec()
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    rows = r.rows
    rows[-1]["outcome"] = "maybe"
    v = _eval_rows(rows, r.led.snapshot())
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "malformed_row"


def test_unknown_kind_in_window_is_undeterminable() -> None:
    r = Rec()
    r.go()
    r.led.launch_attempt(project=P, thread=T, turn_id="X1", role="proposer")
    rows = r.rows
    rows[-1]["kind"] = "something_new"
    v = _eval_rows(rows, r.led.snapshot())
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "malformed_row"


def test_lost_pre_window_attempt_then_after_ok_is_undeterminable() -> None:
    """Round 5 Obj-5-1: a lost pre-window attempt may own the after-zone ok."""
    r = Rec()
    r.fail_next = 1
    r.launch("I1", "implementer", None)  # seq 0 lost
    r.go()  # the gap row is written first, so nothing is pending
    r.launch("I1", "implementer", LaunchOutcome.OK)
    assert r.led.snapshot().unwritten_pending is False
    assert 0 not in {x["seq"] for x in r.rows}
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "pre_window_seq_hole"


def test_lost_pre_window_attempt_then_after_failed_is_undeterminable() -> None:
    """Round 5 Obj-5-1: the same history ending in failed is no NOT_LAUNCHED/spawn_failed."""
    r = Rec()
    r.fail_next = 1
    r.launch("I1", "implementer", None)
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.FAILED)
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "pre_window_seq_hole"
    assert v.spawn_failed is False


def test_lost_pre_window_row_beside_other_ok_turn_is_undeterminable() -> None:
    """A lost row names no turn, so even a fully paired other turn gives no LAUNCHED."""
    r = Rec()
    r.fail_next = 1
    r.launch("I1", "implementer", None)
    r.go()
    r.launch("I2", "implementer", LaunchOutcome.OK)
    v = r.eval()
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "pre_window_seq_hole"


def test_malformed_pre_window_row_then_after_ok_is_undeterminable() -> None:
    """An unreadable pre-window row may hide an attempt just as a lost one does."""
    r = Rec()
    r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="X0")
    r.go()
    r.launch("I1", "implementer", LaunchOutcome.OK)
    rows = r.rows
    rows[0].pop("post_kind")
    v = _eval_rows(rows, r.led.snapshot())
    assert v.verdict is Verdict.UNDETERMINABLE
    assert v.reason == "pre_window_malformed_row"


def test_pre_window_hole_without_after_launch_rows_is_not_launched() -> None:
    """With no after-zone launch rows the hole cannot supply a pairing, so it is not read."""
    r = Rec()
    r.fail_next = 1
    r.launch("I1", "implementer", None)
    r.go()
    v = r.eval()
    assert v.verdict is Verdict.NOT_LAUNCHED
    assert v.spawn_failed is False


# -- other epochs in the same file (msg-13409 §3.2, msg-13432 §3, msg-13435 §2) -----------------


class Shared:
    """Two ledgers (two conductor processes) appending to one file, in call order."""

    def __init__(self) -> None:
        self.lines: list[str] = []
        self.a = TurnLedger(writer=self.lines.append, epoch="A")
        self.b = TurnLedger(writer=self._write_b, epoch="B")
        self.b_fail_next = 0

    def _write_b(self, line: str) -> None:
        if self.b_fail_next:
            self.b_fail_next -= 1
            raise OSError("x")
        self.lines.append(line)

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(x) for x in self.lines]

    def a_go(self) -> None:
        self.a.launch_attempt(project=P, thread=T, turn_id="N1", role="naysayer")
        self.a.launch_result(
            project=P, thread=T, turn_id="N1", role="naysayer", outcome=LaunchOutcome.OK
        )
        att = self.a.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
        self.a.post_done(att, project=P, thread=T, msg_id=ORIGIN, turn_epoch="A")

    def b_launch(self, turn_id: str, outcome: LaunchOutcome | None) -> bool:
        saved = self.b.launch_attempt_saved(
            project=P, thread=T, turn_id=turn_id, role="implementer"
        )
        if saved and outcome is not None:
            self.b.launch_result(
                project=P, thread=T, turn_id=turn_id, role="implementer", outcome=outcome
            )
        return saved

    def a_stop_marker(self) -> None:
        """A's last row before the stop (any row of A for this thread)."""
        self.a.launch_attempt(project=P, thread="other", turn_id="Z", role="proposer")

    def eval(self) -> Any:
        return evaluate_window(
            self.rows,
            project=P,
            thread=T,
            origin_msg_id=ORIGIN,
            source=PostSource.TURN_OUTPUT,
            boundary=self.a.snapshot(),
        )


def test_round14_sequence_other_epoch_cannot_launch_unrecorded() -> None:
    """Round 14: B's launch_attempt and outcome both fail. Under save-before-launch B does not
    launch (saved is False), so the window's not_launched is true, not a misjudgement."""
    s = Shared()
    s.a_go()
    s.b_fail_next = 1
    launched = s.b_launch("I1", LaunchOutcome.OK)
    assert launched is False  # the dispatcher would stop on ledger_yield here
    s.a_stop_marker()
    assert s.eval().verdict is Verdict.NOT_LAUNCHED


def test_other_epoch_attempt_inside_window_is_undeterminable() -> None:
    s = Shared()
    s.a_go()
    assert s.b_launch("I1", None)  # saved, then B stopped before its result
    s.a_stop_marker()
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "cross_epoch_overlap")


def test_other_epoch_attempt_with_result_inside_window_is_undeterminable() -> None:
    s = Shared()
    s.a_go()
    assert s.b_launch("I1", LaunchOutcome.OK)
    s.a_stop_marker()
    assert s.eval().reason == "cross_epoch_overlap"


def test_other_epoch_open_attempt_before_window_is_undeterminable() -> None:
    s = Shared()
    assert s.b_launch("I0", None)  # B's attempt before the window, never resolved
    s.a_go()
    s.a_stop_marker()
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "cross_epoch_open_attempt")


def test_other_epoch_result_only_after_window_start_leaves_attempt_open() -> None:
    s = Shared()
    assert s.b_launch("I0", None)
    s.a_go()
    s.b.launch_result(
        project=P, thread=T, turn_id="I0", role="implementer", outcome=LaunchOutcome.OK
    )
    s.a_stop_marker()
    assert s.eval().reason == "cross_epoch_open_attempt"


def test_other_epoch_only_outside_window_keeps_verdict() -> None:
    """Obj-17-2: the other epoch carries launch_gate_v=1 and left no open attempt before the
    window, and wrote nothing after the window began."""
    s = Shared()
    assert s.b_launch("I0", LaunchOutcome.FAILED)  # resolved before the window
    s.a_go()
    s.a_stop_marker()
    assert all(r["launch_gate_v"] == 1 for r in s.rows)
    assert s.eval().verdict is Verdict.NOT_LAUNCHED


def test_other_epoch_launch_before_snapshot_but_after_last_row_is_undeterminable() -> None:
    """PR #743 Obj-1: B launches between A's last row and A's snapshot. The snapshot cannot
    place B's rows, so a foreign attempt anywhere after the window began is undeterminable."""
    s = Shared()
    s.a_go()
    s.a_stop_marker()
    assert s.b_launch("I1", LaunchOutcome.OK)
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "cross_epoch_overlap")


def test_other_epoch_launch_after_snapshot_is_also_undeterminable() -> None:
    """PR #743 Obj-1 fix_cut: the reversed order (snapshot first) gives the same rows, so it
    gets the same conservative verdict."""
    s = Shared()
    s.a_go()
    s.a_stop_marker()
    boundary = s.a.snapshot()
    assert s.b_launch("I9", None)
    v = evaluate_window(
        s.rows,
        project=P,
        thread=T,
        origin_msg_id=ORIGIN,
        source=PostSource.TURN_OUTPUT,
        boundary=boundary,
    )
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "cross_epoch_overlap")


def _foreign(**over: Any) -> str:
    row = {
        "kind": "launch_attempt",
        "epoch": "B0",
        "seq": 0,
        "project": P,
        "thread": T,
        "turn_id": "I0",
        "role": "implementer",
        "launch_gate_v": 1,
    }
    row.update(over)
    return json.dumps(row)


def test_foreign_attempt_with_unhashable_turn_id_is_undeterminable() -> None:
    """PR #743 Obj-3: a list turn_id must not raise TypeError."""
    s = Shared()
    s.lines.append(_foreign(turn_id=[]))
    s.a_go()
    s.a_stop_marker()
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "cross_epoch_malformed_row")


def test_foreign_result_without_outcome_does_not_close_attempt() -> None:
    """PR #743 Obj-3: a result row lacking its outcome is not completion evidence."""
    s = Shared()
    s.lines.append(_foreign())
    s.lines.append(_foreign(kind="launch_result", seq=1))
    s.a_go()
    s.a_stop_marker()
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "cross_epoch_malformed_row")


@pytest.mark.parametrize("bad", [0, False, True, "", "1", 2, None])
def test_unsupported_launch_gate_v_is_undeterminable(bad: Any) -> None:
    """PR #743 Obj-5: only the integer version 1 counts as the save-before-launch rule."""
    s = Shared()
    s.lines.append(_foreign(kind="launch_result", outcome="ok", launch_gate_v=bad))
    s.a_go()
    s.a_stop_marker()
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "launch_gate_v_missing")


def test_other_epoch_other_thread_is_ignored() -> None:
    s = Shared()
    s.a_go()
    s.b.launch_attempt(project=P, thread="elsewhere", turn_id="I1", role="implementer")
    s.a_stop_marker()
    assert s.eval().verdict is Verdict.NOT_LAUNCHED


def test_row_without_launch_gate_v_before_window_is_undeterminable() -> None:
    s = Shared()
    old = {
        "kind": "launch_result",
        "epoch": "OLD",
        "seq": 0,
        "project": P,
        "thread": "x",
        "turn_id": "q",
        "role": "implementer",
        "outcome": "ok",
    }
    s.lines.append(json.dumps(old))
    s.a_go()
    s.a_stop_marker()
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "launch_gate_v_missing")


def test_row_without_launch_gate_v_after_window_is_undeterminable() -> None:
    """PR #743 round 2 Obj-1: a trailing legacy row may precede the stop snapshot."""
    s = Shared()
    s.a_go()
    s.a_stop_marker()
    s.lines.append(json.dumps({"kind": "gap", "epoch": "OLD", "seq": 0, "lost_seq_ranges": []}))
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "launch_gate_v_missing")


def test_foreign_result_for_other_role_does_not_close_attempt() -> None:
    """PR #743 round 2 Obj-2: a result of another role is not completion evidence."""
    s = Shared()
    s.lines.append(_foreign(role="implementer"))
    s.lines.append(_foreign(kind="launch_result", seq=1, role="naysayer", outcome="ok"))
    s.a_go()
    s.a_stop_marker()
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "cross_epoch_open_attempt")


def test_foreign_result_for_same_role_closes_attempt() -> None:
    s = Shared()
    s.lines.append(_foreign(role="implementer"))
    s.lines.append(_foreign(kind="launch_result", seq=1, role="implementer", outcome="ok"))
    s.a_go()
    s.a_stop_marker()
    assert s.eval().verdict is Verdict.NOT_LAUNCHED


def test_repeated_open_foreign_attempt_key_is_undeterminable() -> None:
    """PR #743 round 3 Obj-1: a second attempt must not overwrite an open one's role."""
    s = Shared()
    s.lines.append(_foreign(role="implementer"))
    s.lines.append(_foreign(seq=1, role="naysayer"))
    s.lines.append(_foreign(kind="launch_result", seq=2, role="naysayer", outcome="ok"))
    s.a_go()
    s.a_stop_marker()
    v = s.eval()
    assert (v.verdict, v.reason) == (Verdict.UNDETERMINABLE, "cross_epoch_malformed_row")
