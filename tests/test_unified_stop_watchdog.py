"""T-unified-stop-watchdog: one watchdog for every stop, with a notice for each.

Two halves:

* the parts -- scope from ``sweep.json``, the conductor tick source, hold handling, reasons, and
  the notifier's first / reminder / resolved / blind notices with delivered-only bookkeeping;
* **the November 2026 stops, replayed** (``test_incident_*``): each stop that the old per-cause
  mechanisms missed or told only once is rebuilt from what the ledger reads, and must open a
  record whose notice names the stop. The incident list and its evidence are in the thread's
  stage-1 report (2026-11-30); the shapes below are taken from the logs it cites.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from test_stall_ledger_d16d_heads import CREATED, LAST, PROJECT, FakeChatroom, FakeClock, _key

from spirrow_mindwire.github.client import OpenPr, PrRef, ReviewInfo
from spirrow_mindwire.stall_ledger.adapters import (
    ChatroomThreadAdapter,
    ProjectControl,
    QuarantineFileAdapter,
    build_pr_observation,
    read_project_control,
)
from spirrow_mindwire.stall_ledger.conductor_source import (
    T_CONDUCTOR_TICK,
    ConductorTickAdapter,
    last_tick_at,
)
from spirrow_mindwire.stall_ledger.driver import (
    TickCounters,
    TickOutcome,
    TickPaths,
    evaluate,
    run_tick,
)
from spirrow_mindwire.stall_ledger.heads import HeadGroup, classify_head
from spirrow_mindwire.stall_ledger.notify import (
    REMIND_EVERY,
    SOURCE_BLIND_AFTER,
    Mode,
    NoticeState,
    apply_delivered,
    mode_from_env,
    open_stops,
    plan,
    run_notify,
)
from spirrow_mindwire.stall_ledger.reasons import UNKNOWN, StateFiles, explain_thread
from spirrow_mindwire.stall_ledger.scope import LoopScope, load_scope, parse_github_remote
from spirrow_mindwire.stall_ledger.store import load_store

STORE = "stall-ledger.json"
EMPTY_FILES = StateFiles({}, {}, {}, {}, {})


def _tick(state: Path, adapters: list[Any], now: datetime) -> TickOutcome:
    return asyncio.run(
        run_tick(
            paths=TickPaths(state_dir=state),
            adapters=adapters,
            now=lambda: now,
            monotonic=FakeClock(),
            out=io.StringIO(),
        )
    )


def _envelope(state: Path) -> dict[str, Any]:
    data = json.loads((state / STORE).read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _scope(**kw: Any) -> LoopScope:
    return LoopScope(projects=(PROJECT,), repos=(), **kw)


# ─── scope ─────────────────────────────────────────────────────────────────────────────


def test_parse_github_remote_shapes() -> None:
    assert parse_github_remote("https://github.com/SpirrowGames/spirrow-lexora") == (
        "SpirrowGames",
        "spirrow-lexora",
    )
    assert parse_github_remote("https://github.com/SpirrowGames/Spirrow-VoxelWorld.git") == (
        "SpirrowGames",
        "Spirrow-VoxelWorld",
    )
    assert parse_github_remote("git@github.com:o/r.git") == ("o", "r")
    assert parse_github_remote("https://example.com/o/r") is None


def test_scope_reads_every_project_and_repo_of_the_sweep(tmp_path: Path) -> None:
    sweep = tmp_path / "sweep.json"
    sweep.write_text(
        json.dumps(
            {
                "projects": ["spirrow-magickit"],
                "clones": {"spirrow-mindwire": "C:/mw", "spirrow-lexora": "C:/lx"},
                "candidates": [
                    {"project": "spirrow-lexora", "thread_id": "T-a"},
                    {"project": "spirrow-conclair", "thread_id": "T-b"},
                ],
            }
        ),
        encoding="utf-8",
    )
    remotes = {
        "C:/mw": "https://github.com/SpirrowGames/spirrow-mindwire.git",
        "C:/lx": "https://github.com/SpirrowGames/spirrow-lexora",
    }
    scope = load_scope(sweep, remote_of=remotes.get)
    assert set(scope.projects) == {
        "spirrow-mindwire",
        "spirrow-lexora",
        "spirrow-conclair",
        "spirrow-magickit",
    }
    assert set(scope.repos) == {
        ("SpirrowGames", "spirrow-mindwire"),
        ("SpirrowGames", "spirrow-lexora"),
    }
    assert scope.registered == {"spirrow-lexora/T-a", "spirrow-conclair/T-b"}
    # conclair has candidates but no clone: its PRs are invisible -- a problem, said out loud.
    assert scope.problems == ("spirrow-conclair: has sweep candidates but no clones entry",)


def test_scope_unreadable_sweep_is_a_problem_not_silence(tmp_path: Path) -> None:
    scope = load_scope(tmp_path / "missing.json")
    assert scope.projects == () and scope.problems


def test_scope_clone_without_github_origin_is_a_problem(tmp_path: Path) -> None:
    sweep = tmp_path / "sweep.json"
    sweep.write_text(json.dumps({"clones": {"p": "C:/x"}}), encoding="utf-8")
    scope = load_scope(sweep, remote_of=lambda _d: None)
    assert scope.repos == () and scope.problems == ("p: clone C:/x has no readable GitHub origin",)


# ─── heads ─────────────────────────────────────────────────────────────────────────────


def test_retired_operator_is_unexplained_and_human_never_opens(tmp_path: Path) -> None:
    room = FakeChatroom(FakeClock())
    room.put("T-op", "x\n\nOPERATOR-TASK: do it\nTIER-C-CHECK: none\nNEXT: operator")
    room.put("T-h", "ask\n\nNEXT: human")
    out = _tick(tmp_path, [ChatroomThreadAdapter(room, PROJECT)], LAST + timedelta(hours=7))
    records = _envelope(tmp_path)["records"]
    assert set(records) == {_key("T-op")}
    assert out.counters.opened == 1


# ─── loop_control ──────────────────────────────────────────────────────────────────────


class _Control:
    def __init__(self, payload: Any) -> None:
        self.payload = payload

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        assert name == "loop_control_get"
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


def test_read_project_control() -> None:
    at = "2026-11-18T00:00:00Z"
    held = asyncio.run(read_project_control(_Control({"desired_state": "hold"}), "p"))
    assert held == ProjectControl(held=True, run_since=None)
    run = asyncio.run(
        read_project_control(_Control({"desired_state": "run", "desired_at": at}), "p")
    )
    assert run == ProjectControl(held=False, run_since=datetime(2026, 11, 18, tzinfo=UTC))
    assert asyncio.run(read_project_control(_Control(RuntimeError("down")), "p")) is None


def test_held_project_opens_nothing_and_resume_restarts_the_clock(tmp_path: Path) -> None:
    room = FakeChatroom(FakeClock())
    room.put("T-a", "x\n\nNEXT: Heisenberg")
    held = ChatroomThreadAdapter(room, PROJECT, control=ProjectControl(held=True, run_since=None))
    assert _tick(tmp_path, [held], LAST + timedelta(days=5)).counters.opened == 0
    resumed_at = LAST + timedelta(days=5)
    running = ChatroomThreadAdapter(
        room, PROJECT, control=ProjectControl(held=False, run_since=resumed_at)
    )
    # Lifting the hold does not turn the old head into an instant stop...
    assert _tick(tmp_path, [running], resumed_at + timedelta(hours=1)).counters.opened == 0
    # ...but 6h without motion after the resume is one.
    assert _tick(tmp_path, [running], resumed_at + timedelta(hours=7)).counters.opened == 1


# ─── conductor source ──────────────────────────────────────────────────────────────────


def _log(dir_: Path, day: str, lines: list[str]) -> Path:
    path = dir_ / f"conductor-{day}.log"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


def test_last_tick_at_reads_the_wrapper_summary_line() -> None:
    text = (
        "[2026-11-25 09:10:01+09:00] [wrapper] sweep list (47 candidates)\n"
        "[2026-11-25 09:12:01+09:00] [wrapper] tick elapsed=118.6s decide=11.5s\n"
        "[2026-11-25 09:12:02+09:00] [wrapper] something after\n"
    )
    assert last_tick_at(text) == datetime.fromisoformat("2026-11-25T09:12:01+09:00")
    assert last_tick_at("nothing here") is None


def test_incident_conductor_silent_for_24h(tmp_path: Path) -> None:
    """2026-11-25 09:12 -> 11-26 09:36 JST: no run started for 24h; nothing noticed."""
    logs = tmp_path / "logs"
    logs.mkdir()
    _log(logs, "2026-11-25", ["[2026-11-25 09:12:01+09:00] [wrapper] tick elapsed=118.6s"])
    last = datetime.fromisoformat("2026-11-25T09:12:01+09:00")
    source = ConductorTickAdapter(logs, "tomtebo")
    state = tmp_path / "state"
    assert _tick(state, [source], last + timedelta(minutes=60)).counters.opened == 0
    assert _tick(state, [source], last + T_CONDUCTOR_TICK + timedelta(minutes=1)).counters.opened
    stops = open_stops(_envelope(state), files=EMPTY_FILES, scope=_scope(), now=last)
    (stop,) = stops
    assert stop.unit == "conductor:tomtebo"
    assert "conductor の tick が完了していない" in stop.reason


def test_planned_stop_marker_declares_the_weekly_reboot(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    _log(logs, "2026-11-29", ["[2026-11-29 02:58:00+09:00] [wrapper] tick elapsed=100.0s"])
    marker = tmp_path / "conductor-stopped.txt"
    marker.write_text("x", encoding="utf-8")
    fresh = ConductorTickAdapter(logs, "h", planned_stop_markers=(marker,))
    result = asyncio.run(fresh.fetch())
    assert result.observations[0].needs_actor is False
    old = datetime.now().timestamp() - timedelta(hours=7).total_seconds()
    os.utime(marker, (old, old))
    result = asyncio.run(fresh.fetch())
    assert result.observations[0].needs_actor is True  # a marker left behind is a stop


def test_no_conductor_log_is_a_failed_source(tmp_path: Path) -> None:
    result = asyncio.run(ConductorTickAdapter(tmp_path / "nope", "h").fetch())
    assert result.report.fetch_outcome.value != "ok"


# ─── reasons ───────────────────────────────────────────────────────────────────────────


def test_reason_unknown_is_said_out_loud() -> None:
    got = explain_thread(PROJECT, "T-a", head=None, files=EMPTY_FILES, scope=_scope(), now=LAST)
    assert got.reason == UNKNOWN
    # 次の一手: 不明, with the facts that are known and where to look.
    assert got.next_action.startswith("不明 (分かっていること: 起動の記録なし")
    assert "state/head_skip.json" in got.next_action
    assert got.causes == ()


def test_reason_names_every_cause_that_holds() -> None:
    files = StateFiles(
        quarantine={f"{PROJECT}/T-a": {"failure_class": "turn_timeout", "exit_code": 1}},
        retry_pending={},
        dirty_clones={"k": {"repo_dir": "C:\\impl\\", "reason": "wrong_head", "since": "t0"}},
        head_skip={"T-a": {"terminal_stop_reason": "no_progress_to_human"}},
        inflight={},
    )
    got = explain_thread(
        PROJECT,
        "T-a",
        head={"group": "A", "detail": "next_participant"},
        files=files,
        scope=_scope(clone_by_project={PROJECT: "C:/impl"}),
        now=LAST,
    )
    words = got.reason
    assert "turn_timeout, exit=1" in words  # a class missing from the words table stays as is
    assert "デフォルトブランチ以外を checkout している (`wrong_head`)" in words
    assert "何も投稿せずに終わり" in words
    assert got.causes == ("quarantined", "clone_dirty_for_thread", "park_no_progress")
    # One next step per cause, each naming who acts.
    assert "Takahito: 続けるなら `pwsh deploy/Clear-Quarantine.ps1 -Thread" in got.next_action
    assert got.next_action.count("tomtebo の直接セッション:") == 2


def test_reason_not_in_the_sweep() -> None:
    got = explain_thread(
        PROJECT,
        "T-x",
        head={"group": "A"},
        files=EMPTY_FILES,
        scope=_scope(registered=frozenset({f"{PROJECT}/T-other"})),
        now=LAST,
    )
    assert "sweep.json に登録されておらず" in got.reason
    assert "config/sweep.json に登録する" in got.next_action


# ─── the November 2026 stops, replayed ─────────────────────────────────────────────────


def test_incident_shared_clone_left_on_a_feature_branch(tmp_path: Path) -> None:
    """11-01 .. 11-09: impl clones parked on a feature branch for 8h..68h, told once."""
    room = FakeChatroom(FakeClock())
    room.put("T-v", "x\n\nNEXT: Heisenberg")
    _tick(tmp_path, [ChatroomThreadAdapter(room, PROJECT)], LAST + timedelta(hours=7))
    files = StateFiles(
        {},
        {},
        {
            "vw": {
                "repo_dir": "C:/workspace/sandbox/voxelworld-impl",
                "reason": "wrong_head",
                "since": "2026-11-01T00:12:00Z",
            }
        },
        {},
        {},
    )
    scope = _scope(clone_by_project={PROJECT: "C:/workspace/sandbox/voxelworld-impl"})
    (stop,) = open_stops(_envelope(tmp_path), files=files, scope=scope, now=LAST)
    assert "共有 clone が汚れていて起動できない (" in stop.reason
    assert "(`wrong_head`)" in stop.reason
    assert stop.next_token == "Heisenberg"


def test_incident_quarantine_after_two_turn_timeouts(tmp_path: Path) -> None:
    """T-daily-patch-notes-and-spec-sync: quarantined 7.7 days; the digest showed a count only."""
    qfile = tmp_path / "quarantine.json"
    qfile.write_text(
        json.dumps(
            {
                f"{PROJECT}/T-daily": {
                    "first_failure_at": "2026-11-04T00:37:00Z",
                    "failure_class": "turn_timeout",
                    "exit_code": 1,
                }
            }
        ),
        encoding="utf-8",
    )
    _tick(tmp_path, [QuarantineFileAdapter(qfile)], datetime(2026, 11, 4, 1, tzinfo=UTC))
    files = StateFiles(json.loads(qfile.read_text(encoding="utf-8")), {}, {}, {}, {})
    (stop,) = open_stops(_envelope(tmp_path), files=files, scope=_scope(), now=LAST)
    assert stop.unit == f"quarantine:{PROJECT}/T-daily"
    assert "隔離 (quarantine) 中" in stop.reason
    assert stop.next_action.startswith("Takahito: 続けるなら `pwsh deploy/Clear-Quarantine.ps1")


def _pr_obs(reviews: list[ReviewInfo], head: str = "H2") -> Any:
    pr = OpenPr(PrRef("SpirrowGames", "spirrow-lexora", 115), False, head, CREATED)
    return build_pr_observation(
        pr=pr,
        head_sha=head,
        reviews=reviews,
        mergeable_state="blocked",
        head_committed_at=LAST,
        ci_definitive=True,
    )


def test_incident_fix_push_never_regated() -> None:
    """lexora#115 / #117, conclair#38, mindwire#582: RC on the old head, fix pushed, no regate.

    The thread parked on ``BLOCKED-ON: pr`` (a declared wait), so the thread side was quiet; the
    PR side sees a current head without a verdict and opens after 12h.
    """
    rc = ReviewInfo(
        login="ops",
        state="CHANGES_REQUESTED",
        commit_id="H1",
        submitted_at="2026-09-01T00:00:00Z",
        review_id="r1",
    )
    obs = _pr_obs([rc], head="H2")
    assert obs.needs_actor is True
    assert obs.note == "pr_no_verdict"
    assert obs.n == timedelta(hours=12)


def test_incident_rc_without_a_fix_push() -> None:
    rc = ReviewInfo(
        login="ops",
        state="CHANGES_REQUESTED",
        commit_id="H2",
        submitted_at="2026-09-01T00:00:00Z",
        review_id="r1",
    )
    assert _pr_obs([rc]).note == "pr_request_changes"


def test_incident_declared_pr_wait_has_a_ceiling(tmp_path: Path) -> None:
    """The same stop seen from the thread: ``BLOCKED-ON: pr`` opens at its 72h ceiling."""
    room = FakeChatroom(FakeClock())
    room.put("T-w", "fix pushed\n\nBLOCKED-ON: pr o/r#115\nNEXT: Bohr")
    adapters = [ChatroomThreadAdapter(room, PROJECT)]
    assert _tick(tmp_path, adapters, LAST + timedelta(hours=71)).counters.opened == 0
    assert _tick(tmp_path, adapters, LAST + timedelta(hours=73)).counters.opened == 1
    (stop,) = open_stops(_envelope(tmp_path), files=EMPTY_FILES, scope=_scope(), now=LAST)
    assert "BLOCKED-ON: pr o/r#115 の待ちが期限 (72h) を超えた" in stop.reason


def test_incident_next_operator_after_retirement(tmp_path: Path) -> None:
    """Six threads sat on ``NEXT: operator`` for up to 17.6 days after 2026-11-10."""
    room = FakeChatroom(FakeClock())
    room.put("T-o", "x\n\nOPERATOR-TASK: deploy\nTIER-C-CHECK: none\nNEXT: operator")
    _tick(tmp_path, [ChatroomThreadAdapter(room, PROJECT)], LAST + timedelta(hours=7))
    (stop,) = open_stops(_envelope(tmp_path), files=EMPTY_FILES, scope=_scope(), now=LAST)
    assert "廃止された operator" in stop.reason


def test_incident_terminal_park_stays_visible(tmp_path: Path) -> None:
    """no_progress_to_human: the head still names a role, the conductor skips it every tick and
    told Discord once. The watchdog keeps it open and reminds every 24h."""
    room = FakeChatroom(FakeClock())
    room.put("T-n", "x\n\nNEXT: Bohr")
    _tick(tmp_path, [ChatroomThreadAdapter(room, PROJECT)], LAST + timedelta(hours=7))
    files = StateFiles({}, {}, {}, {"T-n": {"terminal_stop_reason": "no_progress_to_human"}}, {})
    now = LAST + timedelta(hours=7)
    stops = open_stops(_envelope(tmp_path), files=files, scope=_scope(), now=now)
    state = NoticeState()
    p1 = plan(stops, state=state, failing_sources={}, now=now)
    apply_delivered(state, p1, p1.messages, stops=stops, failing_sources={}, now=now)
    later = now + REMIND_EVERY
    p2 = plan(stops, state=state, failing_sources={}, now=later)
    assert [s.unit for s in p2.reminders] == [_key("T-n")]
    assert "何も投稿せずに終わり" in p2.messages[0].text


def test_incident_preflight_quarantine_and_dirty_clone_are_one_notice_each_reason(
    tmp_path: Path,
) -> None:
    """11-11: nine threads quarantined by one gh outage. One message, grouped by reason."""
    room = FakeChatroom(FakeClock())
    for i in range(9):
        room.put(f"T-{i}", "x\n\nNEXT: Heisenberg")
    _tick(tmp_path, [ChatroomThreadAdapter(room, PROJECT)], LAST + timedelta(hours=7))
    q = {f"{PROJECT}/T-{i}": {"failure_class": "preflight", "exit_code": 1} for i in range(9)}
    files = StateFiles(q, {}, {}, {}, {})
    now = LAST + timedelta(hours=7)
    stops = open_stops(_envelope(tmp_path), files=files, scope=_scope(), now=now)
    p = plan(stops, state=NoticeState(), failing_sources={}, now=now)
    assert len(p.messages) == 1
    assert p.messages[0].text.count("理由:") == 1
    assert p.messages[0].text.count("- スレッド") == 9


# ─── notifier ──────────────────────────────────────────────────────────────────────────


def _one_stop(tmp_path: Path) -> list[Any]:
    room = FakeChatroom(FakeClock())
    room.put("T-a", "x\n\nNEXT: Heisenberg")
    _tick(tmp_path, [ChatroomThreadAdapter(room, PROJECT)], LAST + timedelta(hours=7))
    return open_stops(_envelope(tmp_path), files=EMPTY_FILES, scope=_scope(), now=LAST)


def test_mode_from_env_defaults_to_shadow() -> None:
    assert mode_from_env(None) is Mode.SHADOW
    assert mode_from_env("bogus") is Mode.SHADOW
    assert mode_from_env(" ON ") is Mode.ON
    assert mode_from_env("off") is Mode.OFF


def test_first_then_quiet_then_reminder_then_resolved(tmp_path: Path) -> None:
    stops = _one_stop(tmp_path)
    state = NoticeState()
    now = LAST + timedelta(hours=7)
    p = plan(stops, state=state, failing_sources={}, now=now)
    assert len(p.first) == 1 and p.messages[0].text.startswith("🔴")
    assert UNKNOWN in p.messages[0].text  # nothing explains it: said so
    apply_delivered(state, p, p.messages, stops=stops, failing_sources={}, now=now)
    quiet = plan(stops, state=state, failing_sources={}, now=now + timedelta(hours=1))
    assert quiet.messages == []
    remind = plan(stops, state=state, failing_sources={}, now=now + REMIND_EVERY)
    assert len(remind.reminders) == 1 and remind.messages[0].text.startswith("⏰")
    done = plan([], state=state, failing_sources={}, now=now + timedelta(hours=2))
    assert len(done.resolved) == 1 and done.messages[0].text.startswith("✅")
    apply_delivered(state, done, done.messages, stops=[], failing_sources={}, now=now)
    assert state.records == {}


def test_undelivered_notice_is_sent_again(tmp_path: Path) -> None:
    stops = _one_stop(tmp_path)
    state = NoticeState()
    now = LAST + timedelta(hours=7)
    p = plan(stops, state=state, failing_sources={}, now=now)
    apply_delivered(state, p, [], stops=stops, failing_sources={}, now=now)  # send failed
    again = plan(stops, state=state, failing_sources={}, now=now + timedelta(minutes=15))
    assert len(again.first) == 1


def test_a_source_the_watchdog_cannot_read_is_noticed_after_an_hour() -> None:
    state = NoticeState()
    t0 = LAST
    failing = {"chatroom:spirrow-lexora": "http_error"}
    p0 = plan([], state=state, failing_sources=failing, now=t0)
    assert p0.messages == []
    apply_delivered(state, p0, p0.messages, stops=[], failing_sources=failing, now=t0)
    p1 = plan([], state=state, failing_sources=failing, now=t0 + SOURCE_BLIND_AFTER)
    assert len(p1.blind) == 1 and "chatroom:spirrow-lexora" in p1.messages[0].text
    apply_delivered(state, p1, p1.messages, stops=[], failing_sources=failing, now=t0)
    p2 = plan([], state=state, failing_sources={}, now=t0 + timedelta(hours=2))
    assert p2.recovered == ["chatroom:spirrow-lexora"]


def test_a_failing_source_is_not_blind_just_before_the_hour() -> None:
    """SC-5 (T-conductor-owns-thread-state-machine msg-14768): the blind bound is ``>=``, so one
    second short of SOURCE_BLIND_AFTER is still quiet; the hour itself is pinned above."""
    state = NoticeState()
    failing = {"github:o/r": "partial: 1 of 2 unreadable"}
    p0 = plan([], state=state, failing_sources=failing, now=LAST)
    apply_delivered(state, p0, p0.messages, stops=[], failing_sources=failing, now=LAST)
    early = LAST + SOURCE_BLIND_AFTER - timedelta(seconds=1)
    p1 = plan([], state=state, failing_sources=failing, now=early)
    assert p1.blind == [] and p1.messages == []
    p2 = plan([], state=state, failing_sources=failing, now=LAST + SOURCE_BLIND_AFTER)
    assert [name for name, _o, _s in p2.blind] == ["github:o/r"]


def test_a_source_that_recovers_before_the_hour_is_forgotten() -> None:
    state = NoticeState()
    failing = {"conductor": "file_missing"}
    p = plan([], state=state, failing_sources=failing, now=LAST)
    apply_delivered(state, p, [], stops=[], failing_sources=failing, now=LAST)
    p = plan([], state=state, failing_sources={}, now=LAST + timedelta(minutes=20))
    apply_delivered(state, p, p.messages, stops=[], failing_sources={}, now=LAST)
    assert state.sources == {} and p.messages == []


def test_long_lists_split_under_the_discord_limit(tmp_path: Path) -> None:
    room = FakeChatroom(FakeClock())
    for i in range(120):
        room.put(f"T-a-very-long-thread-name-to-fill-the-message-{i:03d}", "x\n\nNEXT: Heisenberg")
    _tick(tmp_path, [ChatroomThreadAdapter(room, PROJECT)], LAST + timedelta(hours=7))
    stops = open_stops(_envelope(tmp_path), files=EMPTY_FILES, scope=_scope(), now=LAST)
    p = plan(stops, state=NoticeState(), failing_sources={}, now=LAST + timedelta(hours=7))
    assert len(p.messages) > 1
    assert all(len(m.text) <= 1900 for m in p.messages)
    carried = [entry for m in p.messages for entry in m.carries]
    assert len(carried) == 120


def _never_send(_text: str) -> bool:
    raise AssertionError("shadow must not send")


def test_run_notify_shadow_logs_and_keeps_its_own_state(tmp_path: Path) -> None:
    _one_stop(tmp_path)
    lines: list[dict[str, Any]] = []
    run_notify(
        mode=Mode.SHADOW,
        state_dir=tmp_path,
        envelope=_envelope(tmp_path),
        failing_sources={},
        files=EMPTY_FILES,
        scope=_scope(),
        now=LAST + timedelta(hours=7),
        log=lines.append,
        sender=_never_send,
    )
    assert [line["kind"] for line in lines] == ["notify_shadow", "notify"]
    assert (tmp_path / "stall-notify-shadow.json").exists()
    assert not (tmp_path / "stall-notify.json").exists()


def test_run_notify_on_records_only_what_was_delivered(tmp_path: Path) -> None:
    _one_stop(tmp_path)
    sent: list[str] = []
    lines: list[dict[str, Any]] = []
    kw: dict[str, Any] = {
        "mode": Mode.ON,
        "state_dir": tmp_path,
        "envelope": _envelope(tmp_path),
        "failing_sources": {},
        "files": EMPTY_FILES,
        "scope": _scope(),
        "now": LAST + timedelta(hours=7),
        "log": lines.append,
    }
    run_notify(**kw, sender=lambda _t: False)
    assert NoticeState.load(tmp_path / "stall-notify.json").records == {}

    def deliver(text: str) -> bool:
        sent.append(text)
        return True

    run_notify(**kw, sender=deliver)
    assert len(sent) == 1
    assert len(NoticeState.load(tmp_path / "stall-notify.json").records) == 1


def test_run_notify_on_without_a_webhook_fails_loudly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _one_stop(tmp_path)
    monkeypatch.delenv("MINDWIRE_NOTIFY_DISCORD_WEBHOOK", raising=False)
    lines: list[dict[str, Any]] = []
    run_notify(
        mode=Mode.ON,
        state_dir=tmp_path,
        envelope=_envelope(tmp_path),
        failing_sources={},
        files=EMPTY_FILES,
        scope=_scope(),
        now=LAST + timedelta(hours=7),
        log=lines.append,
    )
    assert any(line["kind"] == "notify_failed" for line in lines)
    assert NoticeState.load(tmp_path / "stall-notify.json").records == {}


def test_note_follows_the_record(tmp_path: Path) -> None:
    """A PR's note is written at open and refreshed on later ticks (evidence.note)."""
    rc = ReviewInfo(
        login="ops",
        state="CHANGES_REQUESTED",
        commit_id="H1",
        submitted_at="2026-09-01T00:00:00Z",
        review_id="r1",
    )
    obs = _pr_obs([rc], head="H2")
    store = load_store(tmp_path / STORE, LAST)

    class _Result:
        observations = (obs,)
        complete = False
        unobservable: frozenset[str] = frozenset()

        @staticmethod
        def scope(_u: Any) -> bool:
            return True

    asyncio.run(
        evaluate(
            store=store,
            results=[_Result()],  # type: ignore[list-item]
            now=LAST + timedelta(hours=13),
            log=lambda _l: None,
            counters=TickCounters(),
        )
    )
    (record,) = store.records_raw.values()
    assert record["evidence"]["note"] == obs.note


def test_heads_classify_operator_as_c() -> None:
    head = classify_head(
        "x\n\nOPERATOR-TASK: y\nTIER-C-CHECK: none\nNEXT: operator",
        next_participant=None,
        posted_at=LAST,
    )
    assert head.group is HeadGroup.UNEXPLAINED


def test_pr_review_ledger_threads_are_not_thread_stops(tmp_path: Path) -> None:
    """2026-11-30 dry run: 146 ``T-pr-review-*`` threads read as C (no NEXT line). Their PRs are
    watched as ``pr:`` units; the ledger threads themselves are not stops."""
    room = FakeChatroom(FakeClock())
    room.put("T-pr-review-spirrow-lexora-115", "PR-gate verdict body without a control line")
    room.put("T-real", "x\n\nNEXT: Bohr")
    _tick(tmp_path, [ChatroomThreadAdapter(room, PROJECT)], LAST + timedelta(hours=7))
    assert set(_envelope(tmp_path)["records"]) == {_key("T-real")}
