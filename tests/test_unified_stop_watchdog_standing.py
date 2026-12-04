"""T-unified-stop-watchdog B-1..B-3: stops read whole from the loop's state, not aged by the ledger.

* B-2: a dirty shared clone stops a whole repository; it is notified on the first tick.
* B-3: every hold is on the board with its age; a hold older than 3 days is notified too.
* B-1: a project whose parked index (the human-park list) is not reaching the board is a blind
  source, so a machine park that hands a thread to a human cannot vanish silently.
"""

from __future__ import annotations

import argparse
import asyncio
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.stall_ledger import standing
from spirrow_mindwire.stall_ledger.adapters import ProjectControl, read_project_control
from spirrow_mindwire.stall_ledger.notify import Mode, NoticeState, OpenStop, run_notify
from spirrow_mindwire.stall_ledger.reasons import StateFiles
from spirrow_mindwire.stall_ledger.scope import LoopScope

NOW = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)


def _files(dirty: dict[str, Any] | None = None) -> StateFiles:
    return StateFiles(
        quarantine={}, retry_pending={}, dirty_clones=dirty or {}, head_skip={}, inflight={}
    )


def _cli() -> Any:
    path = Path(__file__).resolve().parent.parent / "scripts" / "stall_ledger_tick.py"
    spec = importlib.util.spec_from_file_location("_usw_tick_standing", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


# ── B-2: a parked clone ───────────────────────────────────────────────────────────────


def test_a_dirty_clone_is_a_stop_of_its_own() -> None:
    files = _files(
        {
            "SpirrowGames/spirrow-mindwire": {
                "repo_dir": "C:/x/spirrow-mindwire",
                "reason": "unpushed",
                "since": "2026-12-01T08:55:00Z",
                "detail": "2 commits ahead",
            }
        }
    )
    (stop,) = standing.clone_stops(files, now=NOW)
    assert stop.unit == "clone:SpirrowGames/spirrow-mindwire"
    assert stop.since == datetime(2026, 12, 1, 8, 55, tzinfo=UTC)
    assert "unpushed" in stop.reason and "2 commits ahead" in stop.reason
    assert "C:/x/spirrow-mindwire" in stop.reason


def test_a_dirty_clone_is_notified_on_the_first_tick(tmp_path: Path) -> None:
    """Five minutes old is old enough: there is no threshold to wait out."""
    files = _files({"k": {"repo_dir": "C:/x", "reason": "dirty", "since": "2026-12-01T08:55:00Z"}})
    logged: list[dict[str, Any]] = []
    plan = run_notify(
        mode=Mode.SHADOW,
        state_dir=tmp_path,
        envelope={},
        failing_sources={},
        files=files,
        scope=LoopScope((), ()),
        now=NOW,
        log=logged.append,
        stops=standing.clone_stops(files, now=NOW),
    )
    assert plan is not None and len(plan.first) == 1
    (shadow,) = [line for line in logged if line["kind"] == "notify_shadow"]
    assert "clone `k`" in shadow["text"]


# ── B-3: holds ────────────────────────────────────────────────────────────────────────


def test_the_control_read_keeps_when_a_hold_began() -> None:
    class _Control:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            return {"desired_state": "hold", "desired_at": "2026-11-27T00:00:00Z"}

    control = asyncio.run(read_project_control(_Control(), "p"))
    assert control == ProjectControl(
        held=True, run_since=None, held_since=datetime(2026, 11, 27, tzinfo=UTC)
    )


def test_every_hold_is_listed_and_only_an_old_one_is_due() -> None:
    controls = {
        "old": ProjectControl(held=True, run_since=None, held_since=NOW - timedelta(days=4)),
        "new": ProjectControl(held=True, run_since=None, held_since=NOW - timedelta(hours=5)),
        "running": ProjectControl(held=False, run_since=NOW - timedelta(days=9)),
        "unread": None,
    }
    holds = standing.hold_stops(controls, now=NOW)
    assert [h.unit for h in holds] == ["hold:new", "hold:old"]
    assert [standing.hold_is_due(h, now=NOW) for h in holds] == [False, True]
    assert all("hold" in h.reason for h in holds)
    assert all(h.remind_every == timedelta(days=7) for h in holds)


def test_a_notified_hold_is_repeated_weekly_not_daily() -> None:
    from spirrow_mindwire.stall_ledger.notify import plan

    (hold,) = standing.hold_stops(
        {"p": ProjectControl(held=True, run_since=None, held_since=NOW - timedelta(days=9))},
        now=NOW,
    )
    sent = (NOW - timedelta(days=2)).isoformat()
    state = NoticeState(records={hold.notice_id: {"last_sent_at": sent}}, sources={})
    assert plan([hold], state=state, failing_sources={}, now=NOW).reminders == []
    later = NOW + timedelta(days=5)
    assert plan([hold], state=state, failing_sources={}, now=later).reminders == [hold]


# ── B-1: the parked index ─────────────────────────────────────────────────────────────


def test_a_failing_parked_index_is_a_blind_source(tmp_path: Path) -> None:
    (tmp_path / standing.PARKED_SYNC_FILE).write_text(
        json.dumps(
            {
                "spirrow-mindwire": {"failures": 3, "reason": "put http_503"},
                "spirrow-docs": {"failures": 0, "reason": None},
            }
        ),
        encoding="utf-8",
    )
    assert standing.parked_sync_failures(tmp_path) == {
        "board-parked:spirrow-mindwire": "人待ちの一覧をボードへ送れていない (put http_503)"
    }


def test_no_parked_index_file_is_not_a_failure(tmp_path: Path) -> None:
    assert standing.parked_sync_failures(tmp_path) == {}


# ── the tick: board gets every hold, Discord only the due ones ────────────────────────


def test_the_tick_puts_every_hold_but_notifies_only_old_ones(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cli = _cli()
    state_dir = tmp_path / "state"
    state_dir.mkdir()
    (state_dir / standing.PARKED_SYNC_FILE).write_text(
        json.dumps({"p": {"failures": 2, "reason": "incomplete read"}}), encoding="utf-8"
    )
    boarded: list[OpenStop] = []
    blinded: dict[str, Any] = {}
    notified: list[OpenStop] = []
    failing_seen: dict[str, str] = {}

    def fake_push(**kwargs: Any) -> Any:
        boarded.extend(kwargs["stops"])
        blinded.update(kwargs["blind"])
        return cli.board.PutResult(True, "http_200")

    def fake_run_notify(**kwargs: Any) -> None:
        notified.extend(kwargs["stops"])
        failing_seen.update(kwargs["failing_sources"])

    monkeypatch.setattr(cli.board, "push", fake_push)
    monkeypatch.setattr(cli, "run_notify", fake_run_notify)
    monkeypatch.setattr(cli, "datetime", _FrozenDatetime)
    controls = {
        "old": ProjectControl(held=True, run_since=None, held_since=NOW - timedelta(days=4)),
        "new": ProjectControl(held=True, run_since=None, held_since=NOW - timedelta(hours=1)),
    }
    args = argparse.Namespace(notify="shadow", host="h")
    cli._notify(args, cli.TickPaths(state_dir=state_dir), [], None, controls)
    assert sorted(s.unit for s in boarded) == ["hold:new", "hold:old"]
    assert [s.unit for s in notified] == ["hold:old"]
    assert "board-parked:p" in blinded and "board-parked:p" in failing_seen
    assert NoticeState.load(state_dir / "stall-notify-shadow.json").records == {}


class _FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz: Any = None) -> Any:
        return NOW
