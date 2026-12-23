"""R-turn writer (T-secretary-guard-carveout stage S; Bohr msg-12853 §1, msg-12861 §1)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spirrow_mindwire.secretary_shadow.turn_ledger import (
    GAP_RANGES_MAX,
    LaunchOutcome,
    TurnLedger,
    read_turn_ledger,
)


class FlakyWriter:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.fail_next = 0

    def __call__(self, line: str) -> None:
        if self.fail_next:
            self.fail_next -= 1
            raise OSError("disk full")
        self.lines.append(line)

    def rows(self) -> list[dict[str, object]]:
        return [json.loads(x) for x in self.lines]


def test_rows_carry_epoch_and_increasing_seq(tmp_path: Path) -> None:
    path = tmp_path / "state" / "turn_ledger.jsonl"
    led = TurnLedger(path, epoch="E1")
    led.launch_attempt(project="p", thread="t", turn_id="T1", role="naysayer")
    led.launch_result(
        project="p", thread="t", turn_id="T1", role="naysayer", outcome=LaunchOutcome.OK
    )
    rows, malformed = read_turn_ledger(path)
    assert malformed == 0
    assert [(r["epoch"], r["seq"], r["kind"]) for r in rows] == [
        ("E1", 0, "launch_attempt"),
        ("E1", 1, "launch_result"),
    ]
    assert led.snapshot().max_seq == 1


def test_new_ledger_gets_fresh_epoch() -> None:
    a = TurnLedger(writer=lambda _l: None)
    b = TurnLedger(writer=lambda _l: None)
    assert a.epoch != b.epoch


def test_failed_write_leaves_a_seq_hole() -> None:
    w = FlakyWriter()
    led = TurnLedger(writer=w, epoch="E")
    led.launch_attempt(project="p", thread="t", turn_id="A", role="implementer")
    w.fail_next = 1
    led.launch_attempt(project="p", thread="t", turn_id="B", role="implementer")
    snap = led.snapshot()
    assert snap.max_seq == 1
    assert snap.unwritten_pending is True
    assert [r["seq"] for r in w.rows()] == [0]


def test_gap_row_written_before_next_row_and_clears_pending() -> None:
    w = FlakyWriter()
    led = TurnLedger(writer=w, epoch="E")
    w.fail_next = 1
    led.launch_attempt(project="p", thread="t", turn_id="A", role="implementer")
    led.launch_attempt(project="p", thread="t", turn_id="B", role="implementer")
    rows = w.rows()
    assert [(r["seq"], r["kind"]) for r in rows] == [(1, "gap"), (2, "launch_attempt")]
    assert rows[0]["lost_seq_ranges"] == [[0, 0]]
    assert led.snapshot().unwritten_pending is False


def test_failed_gap_row_keeps_pending() -> None:
    w = FlakyWriter()
    led = TurnLedger(writer=w, epoch="E")
    w.fail_next = 2  # the row, then its gap row
    led.launch_attempt(project="p", thread="t", turn_id="A", role="implementer")
    led.launch_attempt(project="p", thread="t", turn_id="B", role="implementer")
    assert led.snapshot().unwritten_pending is True


def test_write_failure_never_raises() -> None:
    def boom(_line: str) -> None:
        raise RuntimeError("anything")

    led = TurnLedger(writer=boom, epoch="E")
    attempt = led.post_begin(project="p", thread="t", post_kind="turn_output", turn_id="T")
    led.post_done(attempt, project="p", thread="t", msg_id="m", turn_epoch="E")
    assert led.snapshot().unwritten_pending is True


def test_attempt_no_counts_unwritten_attempts() -> None:
    w = FlakyWriter()
    led = TurnLedger(writer=w, epoch="E")
    w.fail_next = 1
    led.post_begin(project="p", thread="t", post_kind="turn_output", turn_id="T")
    second = led.post_begin(project="p", thread="t", post_kind="turn_output", turn_id="T")
    led.post_done(second, project="p", thread="t", msg_id="M", turn_epoch="E")
    done = next(r for r in w.rows() if r["kind"] == "post_done")
    assert done["attempt_no"] == 2
    assert done["post_attempt_id"] == ["E", second.seq]
    # Only one post_begin row survived, yet the retry is visible.
    assert len([r for r in w.rows() if r["kind"] == "post_begin"]) == 1


def test_post_begin_needs_exactly_one_key() -> None:
    led = TurnLedger(writer=lambda _l: None)
    with pytest.raises(ValueError):
        led.post_begin(project="p", thread="t", post_kind="x")
    with pytest.raises(ValueError):
        led.post_begin(project="p", thread="t", post_kind="x", turn_id="a", relay_target="b")


def test_read_counts_malformed_lines(tmp_path: Path) -> None:
    path = tmp_path / "l.jsonl"
    path.write_text('not json\n{"epoch": "E"}\n{"epoch": "E", "seq": 0, "kind": "gap"}\n\n')
    rows, malformed = read_turn_ledger(path)
    assert malformed == 2
    assert len(rows) == 1


def test_read_missing_file_is_empty(tmp_path: Path) -> None:
    assert read_turn_ledger(tmp_path / "nope.jsonl") == ([], 0)


def test_consecutive_failures_stay_one_range() -> None:
    """Advisory 8: a run of failures (gap rows failing too) is one range, not a growing list."""
    w = FlakyWriter()
    led = TurnLedger(writer=w, epoch="E")
    w.fail_next = 9
    for i in range(5):
        led.launch_attempt(project="p", thread="t", turn_id=f"A{i}", role="implementer")
    assert led._lost == [[0, 8]]
    led.launch_attempt(project="p", thread="t", turn_id="B", role="implementer")
    rows = w.rows()
    assert rows[0]["kind"] == "gap"
    assert rows[0]["lost_seq_ranges"] == [[0, 8]]
    assert led.snapshot().unwritten_pending is False


def test_gap_row_stays_bounded_under_selective_failures() -> None:
    """Round 2 advisory: gap rows failing while ordinary rows succeed leave separated ranges;
    the gap row names at most GAP_RANGES_MAX of them and counts the rest."""
    w = FlakyWriter()
    led = TurnLedger(writer=w, epoch="E")
    n = GAP_RANGES_MAX + 10
    w.fail_next = 1
    led.launch_attempt(project="p", thread="t", turn_id="A", role="implementer")  # seq 0 lost
    for i in range(n):
        w.fail_next = 1  # the gap row fails, the ordinary row after it is written
        led.launch_attempt(project="p", thread="t", turn_id=f"B{i}", role="implementer")
    total = n  # seq 0 and the first failed gap row (seq 1) are one range; the rest separated
    # round 3 advisory: memory keeps only the capped ranges and a count of the rest
    assert len(led._lost) == GAP_RANGES_MAX
    assert led._omitted_ranges == total - GAP_RANGES_MAX
    led.launch_attempt(project="p", thread="t", turn_id="C", role="implementer")
    gap = [r for r in w.rows() if r["kind"] == "gap"][-1]
    ranges = gap["lost_seq_ranges"]
    assert isinstance(ranges, list)
    assert len(ranges) == GAP_RANGES_MAX
    assert gap["omitted_ranges"] == total - GAP_RANGES_MAX
    assert ranges[0] == [0, 1]
    assert led.snapshot().unwritten_pending is False
    assert led._lost == [] and led._omitted_ranges == 0


def test_unicode_line_separators_round_trip(tmp_path: Path) -> None:
    """Finding 6: U+2028 / U+2029 / U+0085 inside a value stay inside one row."""
    path = tmp_path / "l.jsonl"
    led = TurnLedger(path, epoch="E")
    name = "a\u2028b\u2029c\x85d\x0be"
    led.launch_attempt(project="p", thread=name, turn_id="A", role="implementer")
    led.launch_attempt(project="p", thread="t", turn_id="B", role="implementer")
    rows, malformed = read_turn_ledger(path)
    assert malformed == 0
    assert [r["thread"] for r in rows] == [name, "t"]


def test_torn_utf8_line_costs_only_that_line(tmp_path: Path) -> None:
    """Finding 7: a truncated multibyte character spoils one line, not the file."""
    path = tmp_path / "l.jsonl"
    led = TurnLedger(path, epoch="E")
    led.launch_attempt(project="p", thread="t", turn_id="A", role="implementer")
    torn = json.dumps({"epoch": "E", "seq": 1, "thread": "\u3042"}, ensure_ascii=False)
    with path.open("ab") as fh:
        fh.write(torn.encode("utf-8")[:-4])  # cut inside the 3-byte character
        fh.write(b"\n")
    led2 = TurnLedger(path, epoch="E2")
    led2.launch_attempt(project="p", thread="t", turn_id="B", role="implementer")
    rows, malformed = read_turn_ledger(path)
    assert malformed == 1
    assert [r["turn_id"] for r in rows] == ["A", "B"]


def test_contiguous_failure_after_cap_extends_nothing_kept() -> None:
    """Round 3 advisory: once ranges are omitted, a contiguous failure extends the omitted range
    (counted once), never the last kept range."""
    w = FlakyWriter()
    led = TurnLedger(writer=w, epoch="E")
    w.fail_next = 1
    led.launch_attempt(project="p", thread="t", turn_id="A", role="implementer")
    for i in range(GAP_RANGES_MAX + 1):  # [0, 1] then one separated range per iteration
        w.fail_next = 1
        led.launch_attempt(project="p", thread="t", turn_id=f"B{i}", role="implementer")
    assert len(led._lost) == GAP_RANGES_MAX and led._omitted_ranges == 1
    kept_last = list(led._lost[-1])
    w.fail_next = 2  # the gap row (new separated range) and the ordinary row (contiguous)
    led.launch_attempt(project="p", thread="t", turn_id="C", role="implementer")
    assert led._omitted_ranges == 2
    assert led._lost[-1] == kept_last
