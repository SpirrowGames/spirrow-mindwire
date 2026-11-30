"""D-16d-2: the stall digest -- per-record notice state, ack after delivery, a hard size budget.

Spec: T-stalled-pr-has-no-detector msg-10257 §2-§4 as amended by msg-10259 (Obj-8-1..8-5) and
msg-10261 (Obj-9-1..9-3).
"""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from test_stall_ledger_d16d_heads import LAST, FakeChatroom, FakeClock, _tick

from spirrow_mindwire.stall_ledger import digest as dg
from spirrow_mindwire.stall_ledger.driver import pr_listing_snapshot
from spirrow_mindwire.stall_ledger.heartbeat import FetchOutcome, SourceReport
from spirrow_mindwire.stall_ledger.model import Unit, UnitKind
from spirrow_mindwire.stall_ledger.store import PR_LISTING_KEY, THREAD_HEADS_KEY

REPO = Path(__file__).resolve().parent.parent
NOW = datetime(2026, 11, 30, 0, 0, tzinfo=UTC)
BUDGET = 1950


def _iso(at: datetime) -> str:
    return at.isoformat()


def _head(group: str, detail: str) -> dict[str, Any]:
    return {
        "last_msg_id": "m-1",
        "last_activity_at": "2026-11-01T00:00:00Z",
        "group": group,
        "detail": detail,
        "next_token": None,
        "next_participant": None,
        "wait": None,
        "trigger": None,
        "read_at": "2026-11-01T00:00:00Z",
        "posted_at": "2026-11-01T00:00:00Z",
    }


class Env:
    """A store envelope built record by record."""

    def __init__(self) -> None:
        self.data: dict[str, Any] = {
            "schema_version": "1.0",
            "records": {},
            "quarantined_records": {},
            THREAD_HEADS_KEY: {},
        }

    def thread(self, tid: str, group: str, age: timedelta, detail: str = "x") -> str:
        key = f"thread:p/{tid}"
        self.data["records"][key] = {"stall_epoch_start": _iso(NOW - age), "klass": "u"}
        self.data[THREAD_HEADS_KEY][key] = _head(group, detail)
        return key

    def pr(self, slug: str, age: timedelta) -> str:
        key = f"pr:{slug}"
        self.data["records"][key] = {"stall_epoch_start": _iso(NOW - age), "klass": "u"}
        return key

    def listing(self, repo: str, *, complete: bool, open_: list[int]) -> None:
        self.data.setdefault(PR_LISTING_KEY, {})[repo] = {"complete": complete, "open": open_}


HEALTHY = {"kind": "heartbeat", "state": "healthy", "evaluated_at": _iso(NOW - timedelta(hours=1))}


def _render(
    env: Env,
    notified: dict[str, dict[str, Any]] | None = None,
    *,
    now: datetime = NOW,
    budget: int = BUDGET,
    heartbeat: dict[str, Any] | None = HEALTHY,
    lock_present: bool = False,
    notice_status: str = "ok",
) -> dg.RenderResult:
    return dg.render(
        envelope=env.data,
        store_state="schema_version='1.0'",
        notified=notified or {},
        notice_status=notice_status,
        heartbeat=heartbeat,
        lock_present=lock_present,
        now=now,
        budget=budget,
    )


def _keys(result: dg.RenderResult) -> list[str]:
    return [c.key for c in result.posted]


def _write_store(state: Path, env: Env) -> None:
    state.mkdir(parents=True, exist_ok=True)
    (state / "stall-ledger.json").write_text(json.dumps(env.data), encoding="utf-8")


def _ack(state: Path, result: dg.RenderResult, now: datetime = NOW) -> dict[str, Any]:
    return dg.ack(state, [c.ack_entry() for c in result.posted], now=now)


def _state(state: Path) -> dict[str, dict[str, Any]]:
    notified, status = dg.load_state(state / dg.STATE_FILENAME)
    assert status == "ok"
    return notified


# ─── Obj-8-1: candidates, first run, carry-over ────────────────────────────────────────


def test_first_run_lists_every_open_record_including_old_a(tmp_path: Path) -> None:
    env = Env()
    a = env.thread("T-a", "A", timedelta(days=14))
    d = env.thread("T-d", "D", timedelta(days=4))
    result = _render(env)
    assert _keys(result) == [a, d]
    assert all(c.kind == dg.KIND_FIRST for c in result.posted)
    assert result.text is not None and "A p/T-a 14d" in result.text


def test_truncated_records_are_not_acked_and_come_back_next_time(tmp_path: Path) -> None:
    env = Env()
    keys = [env.thread(f"T-{i:02d}", "C", timedelta(days=1, minutes=i)) for i in range(30)]
    _write_store(tmp_path, env)
    first = _render(env, budget=400)
    assert 0 < len(first.posted) < 30
    assert first.text is not None and f"…ほか {30 - len(first.posted)} 件" in first.text
    _ack(tmp_path, first)
    second = _render(env, _state(tmp_path), budget=400)
    assert set(_keys(second)).isdisjoint(_keys(first))
    oldest_first = list(reversed(keys))  # T-29 is the oldest
    assert _keys(first) == oldest_first[: len(first.posted)]
    assert _keys(second) == oldest_first[len(first.posted) :][: len(second.posted)]


def test_a_failed_post_acks_nothing_so_the_same_records_come_back(tmp_path: Path) -> None:
    env = Env()
    env.thread("T-a", "A", timedelta(days=2))
    _write_store(tmp_path, env)
    first = _render(env)
    # the wrapper did not ack (post failed): the state is unchanged, the render is the same
    notified, status = dg.load_state(tmp_path / dg.STATE_FILENAME)
    assert status == "absent"
    assert _keys(_render(env, notified)) == _keys(first)


def test_a_reopened_record_is_a_new_record(tmp_path: Path) -> None:
    env = Env()
    key = env.thread("T-a", "A", timedelta(days=2))
    _write_store(tmp_path, env)
    _ack(tmp_path, _render(env))
    assert _render(env, _state(tmp_path)).posted == ()
    env.data["records"][key]["stall_epoch_start"] = _iso(NOW - timedelta(hours=7))
    assert _keys(_render(env, _state(tmp_path))) == [key]


# ─── Obj-9-2: milestones, render-time values only ──────────────────────────────────────


def test_milestone_crossed_between_render_and_ack_is_not_marked(tmp_path: Path) -> None:
    env = Env()
    key = env.thread("T-a", "A", timedelta(days=6, hours=23, minutes=59))
    _write_store(tmp_path, env)
    first = _render(env)
    assert [(c.kind, c.milestone) for c in first.posted] == [(dg.KIND_FIRST, 0)]
    _ack(tmp_path, first, now=NOW + timedelta(minutes=5))  # ack after the 7d boundary
    assert (
        _state(tmp_path)[dg.notice_id(key, env.data["records"][key]["stall_epoch_start"])][
            "last_milestone"
        ]
        == 0
    )
    later = _render(env, _state(tmp_path), now=NOW + timedelta(minutes=5))
    assert [(c.key, c.kind, c.milestone) for c in later.posted] == [(key, dg.KIND_MILESTONE, 1)]


def test_first_notice_of_an_old_record_skips_past_milestones(tmp_path: Path) -> None:
    env = Env()
    env.thread("T-a", "A", timedelta(days=50))
    _write_store(tmp_path, env)
    first = _render(env)
    assert [c.milestone for c in first.posted] == [7]
    _ack(tmp_path, first)
    assert _render(env, _state(tmp_path), now=NOW + timedelta(days=1)).posted == ()
    again = _render(env, _state(tmp_path), now=NOW + timedelta(days=6))
    assert [(c.kind, c.milestone) for c in again.posted] == [(dg.KIND_MILESTONE, 8)]


def test_ack_never_moves_a_milestone_back(tmp_path: Path) -> None:
    env = Env()
    key = env.thread("T-a", "A", timedelta(days=15))
    _write_store(tmp_path, env)
    epoch = env.data["records"][key]["stall_epoch_start"]
    dg.ack(tmp_path, [{"key": key, "epoch": epoch, "kind": "first", "milestone": 2}], now=NOW)
    dg.ack(tmp_path, [{"key": key, "epoch": epoch, "kind": "milestone", "milestone": 1}], now=NOW)
    assert _state(tmp_path)[dg.notice_id(key, epoch)]["last_milestone"] == 2


# ─── Obj-9-1 / Obj-9-3: order ──────────────────────────────────────────────────────────


def test_group_order_then_first_before_milestone_then_oldest(tmp_path: Path) -> None:
    env = Env()
    c_new = env.thread("T-c-new", "C", timedelta(days=1))
    c_old = env.thread("T-c-old", "C", timedelta(days=3))
    b = env.thread("T-b", "B", timedelta(days=1))
    d = env.thread("T-d", "D", timedelta(days=1))
    pr = env.pr("o/r#1", timedelta(days=1))
    a_ms = env.thread("T-a-ms", "A", timedelta(days=8))
    a_new = env.thread("T-a-new", "A", timedelta(hours=7))
    epoch = env.data["records"][a_ms]["stall_epoch_start"]
    notified = {dg.notice_id(a_ms, epoch): {"last_milestone": 0}}
    assert _keys(_render(env, notified)) == [a_new, a_ms, pr, d, c_old, c_new, b]


def test_an_unknown_group_sorts_last_and_is_never_dropped() -> None:
    weird = dg.Candidate("Z", "thread:p/T-z", _iso(NOW), dg.KIND_FIRST, 0, timedelta(0))
    b = dg.Candidate("B", "thread:p/T-b", _iso(NOW), dg.KIND_FIRST, 0, timedelta(0))
    assert sorted([weird, b], key=dg.Candidate.sort_key) == [b, weird]


def test_a_b_record_is_listed_and_acked(tmp_path: Path) -> None:
    env = Env()
    key = env.thread("T-b", "B", timedelta(days=1))
    _write_store(tmp_path, env)
    result = _render(env)
    assert _keys(result) == [key]
    assert _ack(tmp_path, result)["applied"] == 1
    assert _render(env, _state(tmp_path)).posted == ()


def test_a_flood_of_new_c_does_not_push_out_an_a_milestone(tmp_path: Path) -> None:
    env = Env()
    a = env.thread("T-a", "A", timedelta(days=8))
    for i in range(200):
        env.thread(f"T-c-{i:03d}", "C", timedelta(days=1))
    epoch = env.data["records"][a]["stall_epoch_start"]
    result = _render(env, {dg.notice_id(a, epoch): {"last_milestone": 0}})
    assert result.posted[0].key == a and result.posted[0].kind == dg.KIND_MILESTONE
    assert result.omitted_first > 0


def test_deferred_c_milestones_are_counted_in_the_omission_line() -> None:
    env = Env()
    notified: dict[str, dict[str, Any]] = {}
    for i in range(5):
        key = env.thread(f"T-ms-{i}", "C", timedelta(days=8))
        notified[dg.notice_id(key, env.data["records"][key]["stall_epoch_start"])] = {
            "last_milestone": 0
        }
    for i in range(100):
        env.thread(f"T-new-{i:03d}", "C", timedelta(days=1))
    result = _render(env, notified, budget=900)
    assert all(c.kind == dg.KIND_FIRST for c in result.posted)
    assert result.omitted_milestone == 5
    assert result.text is not None and "節目 5)" in result.text


# ─── Obj-8-3: size ─────────────────────────────────────────────────────────────────────


def test_fifty_long_names_stay_within_the_budget() -> None:
    env = Env()
    for i in range(50):
        env.thread(f"T-{'x' * 150}-{i}", "A", timedelta(days=1))
    result = _render(env)
    assert result.text is not None
    assert dg.message_length(result.text) <= BUDGET
    assert all(len(line) < 120 for line in result.text.splitlines())
    assert result.omitted_first == 50 - len(result.posted) > 0


def test_fixed_part_over_budget_degrades_and_acks_nothing() -> None:
    env = Env()
    env.thread("T-a", "A", timedelta(days=1))
    result = _render(env, budget=40)
    assert result.degraded and result.text is None and result.posted == ()
    assert result.to_json()["posted"] == []


def test_length_counts_utf16_units() -> None:
    assert dg.message_length("…ほか") == 3
    assert dg.message_length("\U0001f600") == 2


# ─── Obj-8-4: pr_gone from the latest listing only ─────────────────────────────────────


def _pr_review_env(complete: bool, open_: list[int]) -> tuple[Env, str]:
    env = Env()
    key = env.thread("T-pr-review-r-5", "C", timedelta(days=2), detail="no_next")
    env.listing("o/r", complete=complete, open_=open_)
    return env, key


def test_pr_gone_is_counted_not_listed() -> None:
    env, key = _pr_review_env(True, [])
    result = _render(env)
    assert key not in _keys(result)
    assert result.text is not None and "PR なし 1" in result.text


def test_open_pr_is_an_ordinary_c_line() -> None:
    env, key = _pr_review_env(True, [5])
    assert _keys(_render(env)) == [key]


def test_reopened_pr_with_an_incomplete_listing_is_a_c_line_with_a_warning() -> None:
    env, key = _pr_review_env(True, [])  # closed: pr_gone
    assert key not in _keys(_render(env))
    env.listing("o/r", complete=False, open_=[])  # reopened, then the listing failed
    result = _render(env)
    assert _keys(result) == [key]
    assert result.text is not None
    assert result.text.splitlines()[0].startswith("⚠ PR listing 不完全: o/r")
    env.listing("o/r", complete=True, open_=[5])  # listing recovered, PR open
    assert _keys(_render(env)) == [key]
    env.listing("o/r", complete=True, open_=[])  # listing recovered, PR gone
    assert key not in _keys(_render(env))


def test_unlisted_repo_is_pr_state_unknown() -> None:
    env = Env()
    key = env.thread("T-pr-review-other-9", "C", timedelta(days=2), detail="no_next")
    env.listing("o/r", complete=True, open_=[])
    result = _render(env)
    assert key not in _keys(result)
    assert result.text is not None and "PR 状態不明 1" in result.text


def test_pr_review_state_cases() -> None:
    listing = {"O/Repo": {"complete": True, "open": [3]}, "x/dup": {}, "y/dup": {}}
    assert dg.pr_review_state("thread:p/T-other", listing) is None
    assert dg.pr_review_state("thread:p/T-pr-review-repo-3", listing) == dg.PR_OPEN
    assert dg.pr_review_state("thread:p/T-pr-review-repo-4", listing) == dg.PR_GONE
    assert dg.pr_review_state("thread:p/T-pr-review-dup-1", listing) == dg.PR_LISTING_INCOMPLETE
    assert dg.pr_review_state("thread:p/T-pr-review-none-1", listing) == dg.PR_STATE_UNKNOWN


def _source(repo: str | None, *, complete: bool, outcome: FetchOutcome, keys: list[str]) -> Any:
    report = SourceReport(
        name="github",
        fetch_outcome=outcome,
        examined=len(keys),
        recognized=min(1, len(keys)),
        unrecognized=max(0, len(keys) - 1),
        observed_format_version="1",
    )
    observed = [SimpleNamespace(unit=Unit(UnitKind.PR, keys[0].partition(":")[2]))] if keys else []
    return SimpleNamespace(
        report=report,
        observations=observed,
        unobservable=frozenset(keys[1:]),
        complete=complete,
        pr_listing_repo=repo,
    )


def test_tick_snapshot_keeps_only_complete_listings_open_sets() -> None:
    results = [
        _source("o/a", complete=True, outcome=FetchOutcome.OK, keys=["pr:o/a#1", "pr:o/a#7"]),
        _source("o/b", complete=False, outcome=FetchOutcome.OK, keys=["pr:o/b#2"]),
        _source("o/c", complete=False, outcome=FetchOutcome.TIMEOUT, keys=[]),
        _source(None, complete=True, outcome=FetchOutcome.OK, keys=[]),
    ]
    assert pr_listing_snapshot(cast(Any, results)) == {
        "o/a": {"complete": True, "open": [1, 7]},
        "o/b": {"complete": False, "open": []},
        "o/c": {"complete": False, "open": []},
    }


def test_tick_rewrites_the_listing_every_tick(tmp_path: Path) -> None:
    room = FakeChatroom(FakeClock())
    room.put("T-a", "x\n\nNEXT: Heisenberg")
    store = tmp_path / "stall-ledger.json"
    store.parent.mkdir(parents=True, exist_ok=True)
    store.write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "records": {},
                "quarantined_records": {},
                PR_LISTING_KEY: {"o/r": {"complete": True, "open": []}},
            }
        ),
        encoding="utf-8",
    )
    _tick(tmp_path, room, LAST + timedelta(hours=1))
    data = json.loads(store.read_text(encoding="utf-8"))
    assert data[PR_LISTING_KEY] == {}  # no github source this tick: nothing is carried over


# ─── health ────────────────────────────────────────────────────────────────────────────


def test_stale_heartbeat_warns_on_the_first_line() -> None:
    env = Env()
    old = {"kind": "heartbeat", "state": "healthy", "evaluated_at": _iso(NOW - timedelta(hours=5))}
    result = _render(env, heartbeat=old)
    assert result.text is not None
    assert result.text.splitlines()[0].startswith("⚠ ledger が止まっている")


def test_missing_heartbeat_warns_and_fresh_one_does_not() -> None:
    env = Env()
    missing = _render(env, heartbeat=None)
    assert missing.text is not None and missing.text.startswith("⚠ ledger が止まっている可能性")
    fresh = _render(env)
    assert fresh.text is not None and "⚠" not in fresh.text


def test_latest_heartbeat_reads_the_newest_evaluated_line(tmp_path: Path) -> None:
    (tmp_path / "stall-ledger-2026-11-29.jsonl").write_text(
        json.dumps({"kind": "heartbeat", "state": "idle", "evaluated_at": "2026-11-29T23:00:00Z"})
        + "\n",
        encoding="utf-8",
    )
    (tmp_path / "stall-ledger-2026-11-30.jsonl").write_text(
        json.dumps({"kind": "heartbeat", "state": "healthy", "evaluated_at": "2026-11-30T00:10Z"})
        + "\n"
        + json.dumps({"kind": "heartbeat", "evaluated": False, "tick_skipped": "locked"})
        + "\n",
        encoding="utf-8",
    )
    hb = dg.latest_heartbeat(tmp_path)
    assert hb is not None and hb["state"] == "healthy"
    assert dg.latest_heartbeat(tmp_path / "none") is None


# ─── Obj-8-2: the ack ──────────────────────────────────────────────────────────────────


def test_ack_refuses_while_the_lock_exists_and_changes_nothing(tmp_path: Path) -> None:
    env = Env()
    env.thread("T-a", "A", timedelta(days=1))
    _write_store(tmp_path, env)
    (tmp_path / dg.STATE_LOCK_FILENAME).write_text("{}", encoding="utf-8")
    with pytest.raises(dg.AckLockHeldError):
        _ack(tmp_path, _render(env))
    assert not (tmp_path / dg.STATE_FILENAME).exists()
    assert (tmp_path / dg.STATE_LOCK_FILENAME).exists()  # not ours: left alone
    result = _render(env, lock_present=True)
    assert result.text is not None and "⚠ ack ロックが残っています" in result.text


def test_ack_releases_its_lock_and_prunes_closed_records(tmp_path: Path) -> None:
    env = Env()
    a = env.thread("T-a", "A", timedelta(days=1))
    env.thread("T-b", "A", timedelta(days=1))
    _write_store(tmp_path, env)
    assert _ack(tmp_path, _render(env))["applied"] == 2
    assert not (tmp_path / dg.STATE_LOCK_FILENAME).exists()
    del env.data["records"][a]
    _write_store(tmp_path, env)
    out = dg.ack(tmp_path, [], now=NOW)
    assert out["pruned"] == 1
    assert [v["key"] for v in _state(tmp_path).values()] == ["thread:p/T-b"]


def test_ack_skips_invalid_entries(tmp_path: Path) -> None:
    out = dg.ack(
        tmp_path, [{"key": "k"}, {"key": "k", "epoch": "e", "kind": "x", "milestone": 0}], now=NOW
    )
    assert out["applied"] == 0 and out["invalid"] == 2


def test_corrupt_notice_state_reads_as_nothing_noticed(tmp_path: Path) -> None:
    (tmp_path / dg.STATE_FILENAME).write_text("{not json", encoding="utf-8")
    assert dg.load_state(tmp_path / dg.STATE_FILENAME) == ({}, "corrupt")
    env = Env()
    env.thread("T-a", "A", timedelta(days=1))
    result = _render(env, notice_status="corrupt")
    assert result.text is not None and "⚠ 通知状態ファイルが読めません" in result.text


# ─── counts, reproduction, CLI ─────────────────────────────────────────────────────────


def test_counts_match_the_report() -> None:
    env = Env()
    env.thread("T-a", "A", timedelta(days=1))
    env.thread("T-c", "C", timedelta(days=1))
    env.thread("T-pr-review-r-1", "C", timedelta(days=1), detail="no_next")
    env.listing("o/r", complete=True, open_=[])
    env.pr("o/r#3", timedelta(days=1))
    result = _render(env)
    assert result.text is not None
    assert "開いている記録: A=1 not_thread=1 D=0 C=2 B=0" in result.text
    assert result.open_total == 4


def test_a_blocked_on_thread_that_opens_appears_in_the_next_digest(tmp_path: Path) -> None:
    room = FakeChatroom(FakeClock())
    room.put("T-wait", "x\n\nBLOCKED-ON: thread p/T-other\nNEXT: Bohr")
    _tick(tmp_path, room, LAST + timedelta(hours=73))
    result = dg.render_from_dir(
        tmp_path, tmp_path / "logs", now=LAST + timedelta(hours=74), budget=BUDGET
    )
    assert [(c.group, c.key) for c in result.posted] == [("D", "thread:p/T-wait")]
    assert result.text is not None and "D p/T-wait 0d" in result.text


def _load_cli() -> Any:
    path = REPO / "scripts" / "stall_ledger_tick.py"
    spec = importlib.util.spec_from_file_location("_d16d2_stall_ledger_tick", path)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cli
    spec.loader.exec_module(cli)
    return cli


def test_cli_render_then_ack(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cli = _load_cli()
    env = Env()
    env.thread("T-a", "A", timedelta(days=1))
    _write_store(tmp_path / "state", env)
    assert cli.main(["--data-dir", str(tmp_path), "--digest-render", "--budget", "1950"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["kind"] == "stall_digest" and len(out["posted"]) == 1
    assert all(ord(ch) < 128 for ch in json.dumps(out))
    posted = tmp_path / "posted.json"
    posted.write_text(json.dumps({"posted": out["posted"]}), encoding="utf-8")
    assert cli.main(["--data-dir", str(tmp_path), "--digest-ack", str(posted)]) == 0
    assert json.loads(capsys.readouterr().out)["applied"] == 1
    (tmp_path / "state" / dg.STATE_LOCK_FILENAME).write_text("{}", encoding="utf-8")
    assert (
        cli.main(["--data-dir", str(tmp_path), "--digest-ack", str(posted)]) == cli.EXIT_ACK_LOCKED
    )
    bad = tmp_path / "bad.json"
    bad.write_text("{", encoding="utf-8")
    assert (
        cli.main(["--data-dir", str(tmp_path), "--digest-ack", str(bad)]) == cli.EXIT_ACK_BAD_INPUT
    )


def test_cli_render_needs_a_budget(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        _load_cli().main(["--data-dir", str(tmp_path), "--digest-render"])
