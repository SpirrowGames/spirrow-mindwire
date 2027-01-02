"""PR 1c: the per-tick attach record and the report notice (msg-15797, Obj-27-1, round 26-29)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spirrow_mindwire.naysayer import attach_tick as tk
from spirrow_mindwire.naysayer.attach_gate import ATTACH_REVIEWS_FILENAME as GATE_REVIEWS

T0 = datetime(2027, 1, 1, tzinfo=UTC)


def _review(path: Path, *, pr: int, at: datetime, msg: int, attached: bool = True) -> None:
    line = {
        "at": at.isoformat(),
        "repo": "o/r",
        "pr": pr,
        "head": f"h{pr}",
        "verdict": "APPROVE",
        "comment_id": f"msg-{msg}",
        "attach_enabled": True,
        "attached": attached,
        "reason": "attached" if attached else "gather_failed",
    }
    with path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(line) + "\n")


def _ticks(*vals: bool) -> list[dict[str, object]]:
    return [
        {"at": (T0 + timedelta(hours=i)).isoformat(), "attach_enabled": v}
        for i, v in enumerate(vals)
    ]


def test_first_record_true_is_activation() -> None:
    assert tk.activation_time(_ticks(True, True)) == T0


def test_only_false_to_true_reactivates() -> None:
    assert tk.activation_time(_ticks(False, False)) is None
    assert tk.activation_time(_ticks(False, True, True)) == T0 + timedelta(hours=1)
    assert tk.activation_time(_ticks(True, False, True)) == T0 + timedelta(hours=2)


def test_effective_source_names_variable_only() -> None:
    assert tk.effective_source({}) == "file"
    assert tk.effective_source({tk.ATTACH_ENV_VAR: "true"}) == f"env:{tk.ATTACH_ENV_VAR}"


def test_deadline_passes_with_no_reviews(tmp_path: Path) -> None:
    tk.run_tick(tmp_path, enabled=True, source="file", now=T0)
    s = tk.run_tick(tmp_path, enabled=True, source="file", now=T0 + timedelta(days=13))
    assert s["notice"] is None
    s = tk.run_tick(tmp_path, enabled=True, source="file", now=T0 + timedelta(days=15))
    assert s["crossed_by"] == "deadline"
    assert s["crossed_at"] == (T0 + tk.DEADLINE).isoformat()
    assert s["notice"] and "attach report due" in s["notice"]


def test_fiftieth_eligible_review_is_a_fallback(tmp_path: Path) -> None:
    tk.run_tick(tmp_path, enabled=True, source="file", now=T0)
    reviews = tmp_path / tk.ATTACH_REVIEWS_FILENAME
    for i in range(49):
        _review(reviews, pr=i, at=T0 + timedelta(hours=1, minutes=i), msg=100 + i)
    s = tk.run_tick(tmp_path, enabled=True, source="file", now=T0 + timedelta(days=2))
    assert s["notice"] is None and s["eligible_reviews"] == 49
    fiftieth = T0 + timedelta(days=3)
    _review(reviews, pr=99, at=fiftieth, msg=500, attached=False)
    s = tk.run_tick(tmp_path, enabled=True, source="file", now=T0 + timedelta(days=4))
    assert s["crossed_by"] == "reviews" and s["crossed_at"] == fiftieth.isoformat()


def test_rerun_spanning_activation_counts_once_in_after_period(tmp_path: Path) -> None:
    reviews = tmp_path / tk.ATTACH_REVIEWS_FILENAME
    _review(reviews, pr=1, at=T0 - timedelta(days=1), msg=10)
    _review(reviews, pr=1, at=T0 + timedelta(hours=1), msg=20)
    _review(reviews, pr=2, at=T0 - timedelta(days=1), msg=11)
    times = tk.eligible_review_times(tk.read_jsonl(reviews), T0)
    assert times == [T0 + timedelta(hours=1)]


def test_rerun_after_crossing_keeps_deadline() -> None:
    times = [T0 + timedelta(minutes=i) for i in range(tk.REVIEW_THRESHOLD)]
    first = tk.evaluate(None, T0, times, T0 + timedelta(days=1))
    assert first.crossed_by == "reviews"
    # a rerun replaces a counted verdict: fewer reviews now, later times
    moved = tk.evaluate(first, T0, times[:10], T0 + timedelta(days=2))
    assert moved.crossed_at == first.crossed_at and moved.crossed_by == "reviews"


def test_new_activation_resets_marker() -> None:
    old = tk.NoticeState(T0, T0 + tk.DEADLINE, "deadline", T0 + tk.DEADLINE)
    later = T0 + timedelta(days=30)
    st = tk.evaluate(old, later, [], later + timedelta(days=1))
    assert st.activation == later and st.crossed_at is None and st.notified_at is None


def test_failed_send_is_retried_with_same_crossing(tmp_path: Path) -> None:
    tk.run_tick(tmp_path, enabled=True, source="file", now=T0)
    s1 = tk.run_tick(tmp_path, enabled=True, source="file", now=T0 + timedelta(days=15))
    # the wrapper's send failed: no mark-notified; the next tick reports the same crossing
    s2 = tk.run_tick(tmp_path, enabled=True, source="file", now=T0 + timedelta(days=16))
    assert s2["notice"] == s1["notice"] and s2["crossed_at"] == s1["crossed_at"]
    assert tk.mark_notified(tmp_path, activation=s2["activation"], now=T0 + timedelta(days=16))
    s3 = tk.run_tick(tmp_path, enabled=True, source="file", now=T0 + timedelta(days=17))
    assert s3["notice"] is None and s3["notified"] is True
    assert s3["crossed_at"] == s1["crossed_at"]


def test_mark_notified_other_activation_is_refused(tmp_path: Path) -> None:
    tk.run_tick(tmp_path, enabled=True, source="file", now=T0)
    tk.run_tick(tmp_path, enabled=True, source="file", now=T0 + timedelta(days=15))
    assert not tk.mark_notified(tmp_path, activation="2026-01-01T00:00:00+00:00", now=T0)


def test_stop_verified_with_no_later_review(tmp_path: Path) -> None:
    tk.run_tick(tmp_path, enabled=True, source="file", now=T0)
    s = tk.run_tick(tmp_path, enabled=False, source="file", now=T0 + timedelta(hours=1))
    assert s["attach_enabled"] is False
    last = tk.read_jsonl(tmp_path / tk.ATTACH_EFFECTIVE_FILENAME)[-1]
    assert last["attach_enabled"] is False and last["source"] == "file"


def test_main_error_is_one_summary_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import spirrow_mindwire.config as cfg

    def boom(_path: object = None) -> object:
        raise RuntimeError("secret detail")

    monkeypatch.setattr(cfg, "load_settings", boom)
    rc = tk.main(["tick"])
    out = capsys.readouterr().out.strip().splitlines()
    assert rc == 1
    assert out == [json.dumps({"result": "error", "error_class": "RuntimeError"})]


def test_reviews_filename_matches() -> None:
    assert tk.ATTACH_REVIEWS_FILENAME == GATE_REVIEWS
