"""T-unified-stop-watchdog, design addendum (Takahito confirmed, 2026-12-01).

1. Every stop notice and board row carries one "次の一手" line: who does what. An unknown cause
   says 不明 and lists the known facts. The causes and their steps are one table (playbook).
2. When a stop clears, the ledger logs what cleared it (progressed / human / unknown), so "how
   often did this cause happen and how long did it take" can be counted later.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.stall_ledger import board, playbook, resolutions, standing
from spirrow_mindwire.stall_ledger.adapters import ProjectControl, pr_note
from spirrow_mindwire.stall_ledger.notify import NoticeState, OpenStop, plan
from spirrow_mindwire.stall_ledger.predicates import PrState
from spirrow_mindwire.stall_ledger.reasons import (
    _HEAD_DETAIL,
    _TERMINAL,
    StateFiles,
    explain,
    explain_thread,
)
from spirrow_mindwire.stall_ledger.scope import LoopScope

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
SRC = Path(__file__).resolve().parent.parent / "src" / "spirrow_mindwire" / "stall_ledger"
EMPTY = StateFiles(quarantine={}, retry_pending={}, dirty_clones={}, head_skip={}, inflight={})
SCOPE = LoopScope((), ())


def _stop(unit: str, reason: str, step: str, *, hours: float = 7) -> OpenStop:
    return OpenStop(
        notice_id=f"{unit}@e",
        unit=unit,
        since=NOW - timedelta(hours=hours),
        next_token=None,
        reason=reason,
        next_action=step,
    )


# ── the table ─────────────────────────────────────────────────────────────────────────


def test_every_row_names_who_and_what() -> None:
    for code, play in playbook.PLAYBOOK.items():
        assert play.reason.strip(), code
        assert play.who is not None, code
        assert play.action.strip(), code


def test_every_code_the_watchdog_picks_is_in_the_table() -> None:
    picked = set(_HEAD_DETAIL.values()) | set(_TERMINAL.values())
    picked |= {"blocked_on_expired", "head_unreadable", "quarantined", "retry_pending"}
    picked |= {"clone_dirty_for_thread", "park_other", "run_unfinished", "not_in_sweep"}
    picked |= {"conductor_silent", "clone_dirty", "hold", "head_none_without_stop"}
    picked |= {"head_none_stop_unreadable", "head_blocked_on_malformed"}
    for source in ("github:o/r", "chatroom:p", "conductor:h", "scope#0", "stall-ledger", "board"):
        picked.add(playbook.blind_code(source) or "missing")
    picked.add(playbook.blind_code("board-parked:p") or "missing")
    states = [
        PrState(True, True, False, False, False, False, False),
        PrState(True, False, False, False, False, False, False),
        PrState(True, False, True, True, False, False, False),
        PrState(True, False, True, False, True, False, False),
        PrState(True, False, True, False, False, False, False),
    ]
    for state in states:
        picked.add(pr_note(state, "dirty").partition(":")[0])
    assert picked <= set(playbook.PLAYBOOK), picked - set(playbook.PLAYBOOK)


def test_the_words_of_a_cause_are_written_only_in_the_table() -> None:
    """No module spells a cause out again (it would drift from the step next to it)."""
    others = [SRC / "reasons.py", SRC / "standing.py", SRC / "adapters.py", SRC / "notify.py"]
    text = "\n".join(p.read_text(encoding="utf-8") for p in others)
    for code, play in playbook.PLAYBOOK.items():
        fixed = re.split(r"[{(]", play.reason, maxsplit=1)[0].strip()
        if len(fixed) >= 6:
            assert fixed not in text, (code, fixed)


def test_the_table_prints_as_markdown() -> None:
    table = playbook.markdown_table()
    assert table.count("\n") == len(playbook.PLAYBOOK) + 1
    assert "| quarantined | 隔離 (quarantine) 中: {words} | Takahito |" in table


# ── 次の一手 on every stop ────────────────────────────────────────────────────────────


def test_a_known_cause_names_who_and_the_command() -> None:
    files = StateFiles(
        quarantine={"p/T-a": {"failure_class": "unknown", "exit_code": 1}},
        retry_pending={},
        dirty_clones={},
        head_skip={},
        inflight={},
    )
    got = explain("quarantine:p/T-a", evidence={}, heads={}, files=files, scope=SCOPE, now=NOW)
    assert got.next_action.startswith("Takahito: 続けるなら `pwsh deploy/Clear-Quarantine.ps1")
    assert got.causes == ("quarantined",)


def test_an_unknown_cause_says_unknown_and_lists_the_facts() -> None:
    files = StateFiles(
        quarantine={},
        retry_pending={},
        dirty_clones={},
        head_skip={"T-a": {"last_launch_at": "2026-12-01T03:00:00Z"}},
        inflight={},
    )
    head = {"group": "A", "last_msg_id": "msg-10400", "last_activity_at": "2026-12-01T02:00:00Z"}
    got = explain_thread(
        "p", "T-a", head=head, files=files, scope=SCOPE, now=NOW, motion_at="2026-12-01T02:00:00Z"
    )
    assert got.reason == "理由不明"
    assert got.next_action.startswith("不明 (分かっていること: ")
    assert "最後の起動 2026-12-01T03:00:00Z" in got.next_action
    assert "最後の msg msg-10400" in got.next_action
    assert "state/head_skip.json" in got.next_action


def test_a_pr_step_names_the_pr() -> None:
    got = explain(
        "pr:o/r#7", evidence={"note": "pr_no_verdict"}, heads={}, files=EMPTY, scope=SCOPE, now=NOW
    )
    assert got.reason == "今の head に gate の verdict が無い (撃ち直し待ちのまま)"
    assert "`/naysayer-review o/r#7 <設計スレッド>`" in got.next_action
    merge = explain(
        "pr:o/r#7",
        evidence={"note": "pr_unmergeable:unstable"},
        heads={},
        files=EMPTY,
        scope=SCOPE,
        now=NOW,
    )
    assert "mergeable_state=unstable" in merge.reason and merge.next_action.startswith("ループ:")


def test_a_pr_note_from_before_the_table_keeps_its_words() -> None:
    got = explain(
        "pr:o/r#7", evidence={"note": "古い文言"}, heads={}, files=EMPTY, scope=SCOPE, now=NOW
    )
    assert got.reason == "古い文言" and got.next_action.startswith("不明")


def test_standing_stops_carry_a_step() -> None:
    files = StateFiles(
        quarantine={},
        retry_pending={},
        dirty_clones={
            "k": {"repo_dir": "C:/x", "reason": "dirty_tree", "since": "2026-12-01T08:00:00Z"}
        },
        head_skip={},
        inflight={},
    )
    (clone,) = standing.clone_stops(files, now=NOW)
    assert "`git -C C:/x status`" in clone.next_action
    (hold,) = standing.hold_stops(
        {"vw": ProjectControl(held=True, run_since=None, held_since=NOW - timedelta(days=9))},
        now=NOW,
    )
    assert hold.next_action.startswith("Takahito: 手動 lane で回しているなら")
    assert "vw を run に戻す" in hold.next_action


def test_the_notice_puts_the_step_under_each_reason() -> None:
    stops = [
        _stop("thread:p/T-a", "理由A", "ループ: 待つ"),
        _stop("thread:p/T-b", "理由A", "ループ: 待つ"),
        _stop("thread:p/T-c", "理由不明", "不明 (分かっていること: 起動の記録なし)"),
    ]
    p = plan(stops, state=NoticeState(), failing_sources={}, now=NOW)
    (message,) = p.messages
    assert "**理由: 理由A**\n次の一手: ループ: 待つ\n- スレッド `p/T-a`" in message.text
    assert message.text.count("次の一手: ループ: 待つ") == 1
    assert "**理由: 理由不明**\n次の一手: 不明 (分かっていること: 起動の記録なし)" in message.text


def test_a_blind_source_line_carries_a_step() -> None:
    state = NoticeState(
        sources={
            "board": {"failing_since": (NOW - timedelta(hours=2)).isoformat()},
            "mystery": {"failing_since": (NOW - timedelta(hours=2)).isoformat()},
        }
    )
    failing = {"board": "http_503", "mystery": "x"}
    (message,) = plan([], state=state, failing_sources=failing, now=NOW).messages
    assert "`board`: http_503 (2.0h 前から) — 次の一手: tomtebo の直接セッション:" in message.text
    assert "`mystery`: x (2.0h 前から) — 次の一手: 不明 (分かっていること:" in message.text


def test_the_board_row_carries_the_step() -> None:
    body = board.payload(
        [_stop("pr:o/r#1", "r", "ループ: x")], {"board-parked:p": ("e", NOW)}, now=NOW
    )
    assert body["stops"][0]["next_action"] == "ループ: x"
    assert body["blind"][0]["next_action"].startswith("tomtebo の直接セッション:")


# ── what cleared a stop ───────────────────────────────────────────────────────────────


def _log(state_dir: Path) -> list[dict[str, Any]]:
    path = state_dir / resolutions.LOG_FILE
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _open(unit: str, *, causes: tuple[str, ...] = ("x",), hours: float = 10) -> OpenStop:
    return OpenStop(
        notice_id=f"{unit}@e",
        unit=unit,
        since=NOW - timedelta(hours=hours),
        next_token=None,
        reason="r",
        causes=causes,
    )


def test_the_first_tick_only_starts_the_list(tmp_path: Path) -> None:
    assert resolutions.track(tmp_path, [_open("thread:p/T-a")], lines=[], now=NOW) == []
    assert _log(tmp_path) == []
    assert (tmp_path / resolutions.OPEN_FILE).exists()


def test_each_way_a_stop_clears_is_logged(tmp_path: Path) -> None:
    units = ["thread:p/T-a", "pr:o/r#1", "quarantine:p/T-q", "hold:vw", "clone:k", "conductor:h"]
    stops = [_open(u, causes=(u.partition(":")[0],)) for u in units]
    resolutions.track(tmp_path, stops, lines=[], now=NOW, clone_reasons={"clone:k": "wrong_head"})
    later = NOW + timedelta(hours=2)
    lines = [
        {
            "kind": "close",
            "record_id": "thread:p/T-a@2026-11-30T00:00:00+00:00",
            "rule": "b",
            "how": "motion",
        },
        {
            "kind": "close",
            "record_id": "pr:o/r#1@2026-11-30T00:00:00+00:00",
            "rule": "a",
            "how": "gone",
        },
    ]
    out = resolutions.track(tmp_path, [], lines=lines, now=later)
    by_unit = {r.unit: (r.resolved_by, r.how) for r in out}
    assert by_unit == {
        "thread:p/T-a": ("progressed", "participant motion"),
        "pr:o/r#1": ("unknown", "gone"),
        "quarantine:p/T-q": ("human", "quarantine entry removed"),
        "hold:vw": ("human", "hold lifted"),
        "clone:k": ("progressed", "clone recovered (wrong_head)"),
        "conductor:h": ("unknown", "no longer listed"),
    }
    rows = _log(tmp_path)
    assert len(rows) == 6 and {r["kind"] for r in rows} == {"stop_resolved"}
    thread = next(r for r in rows if r["unit"] == "thread:p/T-a")
    assert thread["hours"] == 12.0 and thread["causes"] == ["thread"]
    assert thread["first_seen_at"].startswith("2026-12-01T09:00:00")


def test_an_unread_unit_is_carried_not_resolved(tmp_path: Path) -> None:
    resolutions.track(tmp_path, [_open("hold:vw")], lines=[], now=NOW)
    later = NOW + timedelta(minutes=15)
    assert resolutions.track(tmp_path, [], lines=[], now=later, carry={"hold:vw"}) == []
    # Still open next time: it resolves when it is read and really gone.
    (gone,) = resolutions.track(tmp_path, [], lines=[], now=later + timedelta(minutes=15))
    assert gone.unit == "hold:vw"


def test_first_seen_survives_across_ticks(tmp_path: Path) -> None:
    stop = _open("thread:p/T-a")
    resolutions.track(tmp_path, [stop], lines=[], now=NOW)
    resolutions.track(tmp_path, [stop], lines=[], now=NOW + timedelta(hours=1))
    (done,) = resolutions.track(tmp_path, [], lines=[], now=NOW + timedelta(hours=2))
    assert done.first_seen_at.startswith("2026-12-01T09:00:00")


def test_the_log_counts_causes_and_hours(tmp_path: Path) -> None:
    resolutions.track(
        tmp_path,
        [
            _open("thread:p/T-a", causes=("park_no_progress",), hours=4),
            _open("thread:p/T-b", causes=("park_no_progress",), hours=10),
        ],
        lines=[],
        now=NOW,
    )
    resolutions.track(tmp_path, [], lines=[], now=NOW)
    summary = resolutions.summarize(tmp_path / resolutions.LOG_FILE)
    assert summary["park_no_progress"]["count"] == 2
    assert summary["park_no_progress"]["max_hours"] == 10.0
    assert summary["park_no_progress"]["resolved_by"] == {"unknown": 2}


def test_the_driver_says_how_it_closed() -> None:
    assert resolutions.close_rules(
        [
            {"kind": "close", "record_id": "pr:o/r#1@t", "rule": "a", "how": "not_needed"},
            {"kind": "close", "record_id": "thread:p/T@t", "rule": "b"},
        ]
    ) == {"pr:o/r#1": "not_needed", "thread:p/T": "motion"}


def test_the_resolved_notice_says_what_cleared_it() -> None:
    state = NoticeState(
        records={"thread:p/T-a@e": {"unit": "thread:p/T-a", "since": "2026-12-01T00:00:00+00:00"}}
    )
    (message,) = plan(
        [],
        state=state,
        failing_sources={},
        now=NOW,
        resolved_by={"thread:p/T-a@e": resolutions.LABEL["progressed"]},
    ).messages
    assert "スレッド `p/T-a` (9.0h 止まっていた) — 自然に進んだ" in message.text


@pytest.mark.parametrize("raw", ["", "not json", json.dumps({"version": 99})])
def test_an_unreadable_open_list_starts_over_without_logging(tmp_path: Path, raw: str) -> None:
    (tmp_path / resolutions.OPEN_FILE).write_text(raw, encoding="utf-8")
    assert resolutions.track(tmp_path, [], lines=[], now=NOW) == []
    assert _log(tmp_path) == []


@pytest.mark.parametrize(
    ("detail", "words"),
    [
        ("none_stop_absent", "NEXT: none だけで、上に STOP: 行が無い"),
        (
            "none_stop_malformed",
            "NEXT: none の上の STOP: 行が読めない: "
            "NEXT: none の上の STOP: 行の書式が誤っている (`none_stop_malformed`)",
        ),
        (
            "blocked_on_bad_wake",
            "BLOCKED-ON: 行が読めない: "
            "BLOCKED-ON: の下の NEXT: が起こせる role ではない (`blocked_on_bad_wake`)",
        ),
        ("something_new", "head の制御行が読めない: something_new"),
    ],
)
def test_a_raw_head_detail_is_put_in_words(detail: str, words: str) -> None:
    """Measured 2026-12-01: ``none_stop_absent`` reached the notice as is."""
    got = explain_thread(
        "p", "T", head={"group": "C", "detail": detail}, files=EMPTY, scope=SCOPE, now=NOW
    )
    assert got.reason.startswith(words)
    assert got.next_action.startswith("tomtebo の直接セッション:")


def test_a_heading_never_ends_a_message_alone() -> None:
    """Measured 2026-12-01: a reason heading closed one message and its rows opened the next."""
    filler = [
        _stop(f"thread:p/T-{i:02d}", "理由 " + "x" * 40, "ループ: 待つ " + "y" * 40)
        for i in range(30)
    ]
    long_group = [_stop("thread:p/T-zz", "別の理由 " + "z" * 600, "ループ: " + "w" * 600, hours=1)]
    p = plan(filler + long_group, state=NoticeState(), failing_sources={}, now=NOW)
    assert len(p.messages) == 2
    for message in p.messages:
        last_block = message.text.rsplit("\n\n", 1)[-1]
        assert "\n- " in last_block, message.text[-400:]


def test_every_machine_value_that_reaches_a_reason_has_words() -> None:
    """PR-2: the enums whose values reach a reason's fields are all in DETAIL_WORDS.

    A value added to one of them later shows up raw in the notice; this test names it.
    """
    from spirrow_mindwire.clone_guard import DirtyCloneReason
    from spirrow_mindwire.conductor.handoff import MalformedHandoff, StopStatus
    from spirrow_mindwire.stall_ledger.playbook import DETAIL_WORDS

    values = [m.value for m in MalformedHandoff]
    values += [f"none_stop_{s.value}" for s in StopStatus if s not in (StopStatus.DONE,)]
    values += [r.value for r in DirtyCloneReason]
    missing = [v for v in values if v not in DETAIL_WORDS and v != "none_stop_absent"]
    assert missing == []


def test_quarantine_and_retry_words_keep_the_raw_value() -> None:
    files = StateFiles(
        quarantine={
            "p/T": {
                "failure_class": "conductor-timeout",
                "stop_reason": "stalled_to_human",
                "exit_code": 3,
            }
        },
        retry_pending={"p/T": {"error_code": "adapter.turn_timeout"}},
        dirty_clones={},
        head_skip={},
        inflight={},
    )
    got = explain_thread("p", "T", head=None, files=files, scope=SCOPE, now=NOW)
    assert "conductor の時間切れ (`conductor-timeout`)" in got.reason
    assert "同じ head で起動を繰り返したため人に渡した (`stalled_to_human`)" in got.reason
    assert "exit=3" in got.reason
    assert "異常終了して再試行待ち: 1 ターンの時間切れ (`adapter.turn_timeout`)" in got.reason
