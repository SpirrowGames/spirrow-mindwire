"""R-turn writer (T-secretary-guard-carveout stage S; Bohr msg-12853 §1, msg-12861 §1)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from spirrow_mindwire.secretary_shadow.turn_ledger import (
    _LOCK_POLL_S,
    GAP_RANGES_MAX,
    LAUNCH_GATE_V,
    LaunchOutcome,
    LedgerLockTimeoutError,
    TurnLedger,
    _acquire_within,
    lock_path_for,
    read_turn_ledger,
)
from spirrow_mindwire.stall_ledger.lock import LedgerLock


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


# -- cross-process serialization (msg-13409 §3.1 / msg-13411 §1-2) -----------------------------

_CHILD = """
import sys, time
from pathlib import Path
from spirrow_mindwire.secretary_shadow.turn_ledger import TurnLedger
path, epoch, n, go = Path(sys.argv[1]), sys.argv[2], int(sys.argv[3]), Path(sys.argv[4])
led = TurnLedger(path, epoch=epoch, lock_wait_s=30.0)
Path(sys.argv[5]).write_text("ready")
while not go.exists():
    time.sleep(0.005)
for i in range(n):
    led.launch_attempt(project="p", thread="t", turn_id=f"{epoch}-{i}", role="implementer")
assert led.snapshot().unwritten_pending is False
"""


def _assert_epochs_contiguous_in_file_order(rows: list[dict[str, object]], n: int) -> None:
    by_epoch: dict[object, list[object]] = {}
    for r in rows:
        by_epoch.setdefault(r["epoch"], []).append(r["seq"])
    assert by_epoch, "no row was stored"
    for seqs in by_epoch.values():
        assert seqs == list(range(n))


def test_concurrent_processes_lose_no_row(tmp_path: Path) -> None:
    """Real processes appending at once keep every row; each epoch's seqs run 0..n-1 in the
    order they were stored (msg-13411 §2, msg-13060 §3.3)."""
    path = tmp_path / "state" / "turn_ledger.jsonl"
    go = tmp_path / "go"
    n, procs = 150, 4
    src = str(Path(__file__).resolve().parents[1] / "src")
    env = {**os.environ, "PYTHONPATH": src + os.pathsep + os.environ.get("PYTHONPATH", "")}
    ready = [tmp_path / f"ready-{k}" for k in range(procs)]
    children: list[subprocess.Popen[bytes]] = []
    try:
        for k in range(procs):
            children.append(
                subprocess.Popen(
                    [
                        sys.executable,
                        "-c",
                        _CHILD,
                        str(path),
                        f"P{k}",
                        str(n),
                        str(go),
                        str(ready[k]),
                    ],
                    env=env,
                )
            )
        # Start only once every child has built its ledger and reached the barrier.
        deadline = time.monotonic() + 120
        while not all(r.exists() for r in ready):
            assert all(c.poll() is None for c in children), "a child exited before the barrier"
            assert time.monotonic() < deadline, "children did not reach the barrier"
            time.sleep(0.01)
        go.write_text("go")
        for c in children:
            assert c.wait(timeout=120) == 0
    finally:
        for c in children:
            if c.poll() is None:
                c.kill()
            c.wait()
    rows, malformed = read_turn_ledger(path)
    assert malformed == 0
    assert len(rows) == n * procs
    assert all(r["kind"] == "launch_attempt" for r in rows)  # no gap: no write failed
    assert {r["epoch"] for r in rows} == {f"P{k}" for k in range(procs)}
    _assert_epochs_contiguous_in_file_order(rows, n)


def test_concurrent_threads_store_seqs_in_order(tmp_path: Path) -> None:
    """Inside one process the seq is taken and written under one lock, so the file order is the
    seq order (msg-13060 §3.3: a write order flipped after numbering would show here)."""
    path = tmp_path / "l.jsonl"
    led = TurnLedger(path, epoch="E")
    per, workers = 50, 8

    def work(k: int) -> None:
        for i in range(per):
            led.launch_attempt(project="p", thread="t", turn_id=f"{k}-{i}", role="implementer")

    threads = [threading.Thread(target=work, args=(k,)) for k in range(workers)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    rows, malformed = read_turn_ledger(path)
    assert malformed == 0
    assert len(rows) == per * workers
    assert {r["epoch"] for r in rows} == {"E"}
    assert [r["seq"] for r in rows] == list(range(per * workers))


def test_lock_timeout_is_a_failed_write(tmp_path: Path) -> None:
    """A lock not taken within lock_wait_s is a failed write: no exception reaches the caller,
    the seq is a hole, and the next write after the lock frees carries the gap row."""
    path = tmp_path / "l.jsonl"
    led = TurnLedger(path, epoch="E", lock_wait_s=0.05)
    holder = LedgerLock(lock_path_for(path))
    assert holder.acquire({"pid": os.getpid()})
    try:
        seq = led.launch_attempt(project="p", thread="t", turn_id="A", role="implementer")
    finally:
        holder.release()
    assert seq == 0
    assert led.snapshot().unwritten_pending is True
    assert read_turn_ledger(path) == ([], 0)
    led.launch_attempt(project="p", thread="t", turn_id="B", role="implementer")
    rows, _ = read_turn_ledger(path)
    assert [(r["seq"], r["kind"]) for r in rows] == [(1, "gap"), (2, "launch_attempt")]
    assert rows[0]["lost_seq_ranges"] == [[0, 0]]
    assert led.snapshot().unwritten_pending is False


def test_lock_file_is_a_side_file(tmp_path: Path) -> None:
    path = tmp_path / "state" / "turn_ledger.jsonl"
    TurnLedger(path, epoch="E").launch_attempt(
        project="p", thread="t", turn_id="A", role="implementer"
    )
    assert lock_path_for(path) == tmp_path / "state" / "turn_ledger.jsonl.lock"
    assert lock_path_for(path).exists()
    assert len(read_turn_ledger(path)[0]) == 1


class _FakeClock:
    def __init__(self) -> None:
        self.now = 0.0
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, s: float) -> None:
        self.sleeps.append(s)
        self.now += s


class _FakeLock:
    """Held by someone else until ``free_at`` on the fake clock."""

    def __init__(self, clock: _FakeClock, free_at: float) -> None:
        self.clock = clock
        self.free_at = free_at
        self.attempts: list[float] = []

    def acquire(self, payload: dict[str, object]) -> bool:
        self.attempts.append(self.clock.now)
        return self.clock.now >= self.free_at


def test_no_lock_attempt_after_the_deadline() -> None:
    """PR #742 round 1: with a 1 ms budget and the holder leaving at 5 ms, the old 10 ms poll
    took the lock at 10 ms. Now the sleep is capped at the budget left and no attempt is made
    at or after the deadline, so it times out."""
    clock = _FakeClock()
    lock = _FakeLock(clock, free_at=0.005)
    with pytest.raises(LedgerLockTimeoutError):
        _acquire_within(lock, 0.001, clock=clock, sleep=clock.sleep)
    assert lock.attempts[0] == 0.0  # the first attempt is immediate
    assert all(t < 0.001 for t in lock.attempts)
    assert sum(clock.sleeps) <= 0.001 + 1e-12


def test_lock_taken_within_the_budget() -> None:
    clock = _FakeClock()
    lock = _FakeLock(clock, free_at=0.025)
    _acquire_within(lock, 1.0, clock=clock, sleep=clock.sleep)
    assert all(s <= _LOCK_POLL_S for s in clock.sleeps)
    assert lock.attempts[-1] >= 0.025 and lock.attempts[-1] < 1.0


def test_zero_wait_is_one_immediate_attempt() -> None:
    clock = _FakeClock()
    lock = _FakeLock(clock, free_at=1.0)
    with pytest.raises(LedgerLockTimeoutError):
        _acquire_within(lock, 0.0, clock=clock, sleep=clock.sleep)
    assert lock.attempts == [0.0] and clock.sleeps == []


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -float("inf"), -0.5, True, "1"])
def test_lock_wait_must_be_finite_and_nonnegative(tmp_path: Path, bad: object) -> None:
    """PR #742 round 1: NaN or infinity would make the wait unbounded; both constructor paths
    refuse them."""
    with pytest.raises(ValueError):
        TurnLedger(tmp_path / "l.jsonl", lock_wait_s=bad)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        TurnLedger(writer=FlakyWriter(), lock_wait_s=bad)  # type: ignore[arg-type]


# -- save before launch (msg-13432 §2-3, msg-13435; Einstein round 17 Obj-17-3) ----------------


class ScriptedWriter:
    """Fails the calls whose 0-based index is in ``fail_at``; keeps the others."""

    def __init__(self, fail_at: set[int]) -> None:
        self.fail_at = fail_at
        self.calls = 0
        self.lines: list[str] = []

    def __call__(self, line: str) -> None:
        i = self.calls
        self.calls += 1
        if i in self.fail_at:
            raise OSError("write failed")
        self.lines.append(line)

    def rows(self) -> list[dict[str, object]]:
        return [json.loads(x) for x in self.lines]


def _saved(led: TurnLedger, turn_id: str = "A") -> bool:
    return led.launch_attempt_saved(project="p", thread="t", turn_id=turn_id, role="implementer")


def test_launch_attempt_saved_true_only_when_written(tmp_path: Path) -> None:
    path = tmp_path / "l.jsonl"
    led = TurnLedger(path, epoch="E")
    assert _saved(led) is True
    rows, _ = read_turn_ledger(path)
    assert [(r["seq"], r["kind"], r["turn_id"]) for r in rows] == [(0, "launch_attempt", "A")]


class _CloseFails:
    """A file object whose writes land but whose close raises."""

    def __init__(self, real: object) -> None:
        self._real = real

    def __enter__(self) -> _CloseFails:
        return self

    def write(self, data: str) -> int:
        return self._real.write(data)  # type: ignore[attr-defined, no-any-return]

    def __exit__(self, *exc: object) -> None:
        self._real.close()  # type: ignore[attr-defined]
        raise OSError("close failed")


def test_launch_attempt_saved_false_on_every_failure_point(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Lock not taken, write raising, close raising, and a gap row that was written while the
    checked row itself failed: each is ``False``."""
    # 1. lock not taken in time
    path = tmp_path / "lock.jsonl"
    led = TurnLedger(path, epoch="E", lock_wait_s=0.0)
    holder = LedgerLock(lock_path_for(path))
    assert holder.acquire({"pid": os.getpid()})
    try:
        assert _saved(led) is False
    finally:
        holder.release()

    # 2. the write itself raises
    assert _saved(TurnLedger(writer=ScriptedWriter({0}), epoch="E")) is False

    # 3. the write lands but the close raises (lock was taken)
    path3 = tmp_path / "close.jsonl"
    led3 = TurnLedger(path3, epoch="E")
    real_open = Path.open

    def open_close_fails(self: Path, *a: object, **k: object) -> object:
        fh = real_open(self, *a, **k)  # type: ignore[call-overload]
        return _CloseFails(fh) if self == path3 else fh

    monkeypatch.setattr(Path, "open", open_close_fails)
    assert _saved(led3) is False
    monkeypatch.undo()

    # 4. a pending gap row is written, then the checked row fails: still False
    w = ScriptedWriter({0, 2})
    led4 = TurnLedger(writer=w, epoch="E")
    led4.launch_attempt(project="p", thread="t", turn_id="X", role="implementer")  # seq 0 lost
    assert _saved(led4, "Y") is False
    assert [(r["kind"], r["seq"]) for r in w.rows()] == [("gap", 1)]


def test_unsaved_launch_attempt_is_a_hole_with_a_gap() -> None:
    """The checked entry shares the append path: its failed seq is accounted like any other."""
    w = ScriptedWriter({0})
    led = TurnLedger(writer=w, epoch="E")
    assert _saved(led, "A") is False
    assert led.snapshot().unwritten_pending is True
    assert _saved(led, "B") is True
    rows = w.rows()
    assert [(r["seq"], r["kind"]) for r in rows] == [(1, "gap"), (2, "launch_attempt")]
    assert rows[0]["lost_seq_ranges"] == [[0, 0]]
    assert led.snapshot().unwritten_pending is False


def test_every_row_carries_launch_gate_v() -> None:
    w = ScriptedWriter({0})
    led = TurnLedger(writer=w, epoch="E")
    led.launch_attempt(project="p", thread="t", turn_id="A", role="implementer")  # lost
    led.launch_result(
        project="p", thread="t", turn_id="A", role="implementer", outcome=LaunchOutcome.OK
    )
    attempt = led.post_begin(project="p", thread="t", post_kind="turn", turn_id="A")
    led.post_done(attempt, project="p", thread="t", msg_id="m1")
    rows = w.rows()
    assert [r["kind"] for r in rows] == ["gap", "launch_result", "post_begin", "post_done"]
    assert all(r["launch_gate_v"] == LAUNCH_GATE_V for r in rows)
