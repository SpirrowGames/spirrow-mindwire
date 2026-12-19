"""D-1/D-2 window verdict (T-secretary-guard-carveout stage S, Bohr msg-12853 … msg-12861)."""

from __future__ import annotations

import json
from typing import Any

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
    assert v.reason == "attempt_without_result"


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
    assert v.reason == "attempt_without_result"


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
