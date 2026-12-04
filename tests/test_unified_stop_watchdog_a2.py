"""T-unified-stop-watchdog A-2: a declared wait whose condition holds, but whose wake never came.

Takahito 2026-12-01: only the arms a program can decide (pr merge/close, thread close, deploy
done); the threshold (1h) was left to the implementation. See ``stall_ledger/unwoken.py``.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.github.client import PrRef, PrResolution, PrState
from spirrow_mindwire.park_wake.decide import MONOTONIC, Fact, ThreadTarget
from spirrow_mindwire.stall_ledger import unwoken
from spirrow_mindwire.stall_ledger.notify import OpenStop
from spirrow_mindwire.stall_ledger.playbook import PLAYBOOK, one
from spirrow_mindwire.stall_ledger.scope import LoopScope
from spirrow_mindwire.stall_ledger.standing import merge_early, unwoken_stops

T0 = datetime(2026, 12, 4, 0, 0, tzinfo=UTC)
SCOPE = LoopScope(("p", "q"), ())
TIMEOUT = timedelta(seconds=5)


def _wait(
    msg: str = "msg-1", trigger: str = "pr o/r#5", wake: str = "Heisenberg"
) -> dict[str, Any]:
    return {
        "last_msg_id": msg,
        "group": "D",
        "detail": "blocked_on",
        "wait": "manual",
        "trigger": trigger,
        "next_token": wake,
    }


class FakeMcp:
    def __init__(
        self, threads: dict[str, str] | None = None, deploys: dict[str, str] | None = None
    ):
        self.threads = threads or {}
        self.deploys = deploys or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if name == "chatroom_get_thread":
            key = f"{arguments['project']}/{arguments['thread_id']}"
            if key not in self.threads:
                raise RuntimeError("unreachable")
            return {"thread": {"status": self.threads[key]}}
        if name == "deploy_status":
            return {"request": {"status": self.deploys[arguments["request_id"]]}}
        raise AssertionError(name)


class FakeGitHub:
    def __init__(self, states: dict[int, tuple[PrResolution, bool]]):
        self.states = states
        self.calls = 0
        self.read_keys: list[str] = []

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        self.calls += 1
        self.read_keys.append(f"pr:{pr.owner}/{pr.repo}#{pr.number}")
        resolution, merged = self.states[pr.number]
        return PrState(ref=pr, resolution=resolution, merged=merged)


def _read(heads: dict[str, Any], mcp: Any = None, gh: Any = None) -> dict[str, tuple[Fact, str]]:
    found = unwoken.waits(heads, scope=SCOPE)
    facts, _ = asyncio.run(unwoken.read_facts(found, mcp=mcp, gh=gh, timeout=TIMEOUT))
    return facts


# ─── Which waits are watched ─────────────────────────────────────────────────────────


def test_the_watched_arms_are_the_monotonic_ones() -> None:
    assert {arm for arm, mono in MONOTONIC.items() if mono} == unwoken.WATCHED_ARMS


def test_only_program_decidable_waits_of_swept_running_projects_are_read() -> None:
    heads = {
        "thread:p/T-pr": _wait(trigger="pr o/r#5"),
        "thread:p/T-thread": _wait(trigger="thread q/T-x"),
        "thread:p/T-deploy": _wait(trigger="deploy req-1"),
        "thread:p/T-queue": _wait(trigger="queue-empty p"),
        "thread:p/T-human": {**_wait(), "detail": "next_human", "trigger": None},
        "thread:p/T-bad": _wait(trigger="pr not-a-ref"),
        "thread:held/T-a": _wait(),
        "thread:other/T-a": _wait(),
        "pr:o/r#1": _wait(),
    }
    found = unwoken.waits(heads, scope=LoopScope(("p", "held"), ()), held={"held"})
    assert [(w.unit, w.trigger.key) for w in found] == [
        ("thread:p/T-deploy", "deploy:req-1"),
        ("thread:p/T-pr", "pr:o/r#5"),
        ("thread:p/T-thread", "thread:q/T-x"),
    ]


def test_a_thread_trigger_without_a_project_is_the_waiting_threads_own() -> None:
    (wait,) = unwoken.waits({"thread:p/T-a": _wait(trigger="thread T-x")}, scope=SCOPE)
    assert wait.trigger.target == ThreadTarget("p", "T-x")


def test_the_head_cache_trigger_is_what_classify_head_writes() -> None:
    from spirrow_mindwire.stall_ledger.heads import classify_head

    head = classify_head(
        "待つ\n\nBLOCKED-ON: pr SpirrowGames/spirrow-mindwire#597\nNEXT: Heisenberg",
        next_participant=None,
        posted_at=T0,
    )
    assert head.detail == "blocked_on"
    row = {**_wait(), "trigger": head.trigger, "next_token": head.next_token}
    (wait,) = unwoken.waits({"thread:p/T-a": row}, scope=SCOPE)
    assert wait.trigger.key == "pr:SpirrowGames/spirrow-mindwire#597"
    assert wait.wake == "Heisenberg"


# ─── Reading the facts ───────────────────────────────────────────────────────────────


def test_each_arm_reads_as_held_when_its_condition_holds() -> None:
    heads = {
        "thread:p/T-pr": _wait(trigger="pr o/r#5"),
        "thread:p/T-closed": _wait(trigger="pr o/r#6"),
        "thread:p/T-open": _wait(trigger="pr o/r#7"),
        "thread:p/T-thread": _wait(trigger="thread q/T-x"),
        "thread:p/T-live": _wait(trigger="thread q/T-y"),
        "thread:p/T-deploy": _wait(trigger="deploy req-1"),
    }
    gh = FakeGitHub(
        {
            5: (PrResolution.CLOSED, True),
            6: (PrResolution.CLOSED, False),
            7: (PrResolution.OPEN, False),
        }
    )
    mcp = FakeMcp({"q/T-x": "resolved", "q/T-y": "active"}, {"req-1": "succeeded"})
    facts = _read(heads, mcp, gh)
    assert {k: f for k, (f, _) in facts.items()} == {
        "pr:o/r#5": Fact.FIRED,
        "pr:o/r#6": Fact.FIRED,
        "pr:o/r#7": Fact.NOT_FIRED,
        "thread:q/T-x": Fact.FIRED,
        "thread:q/T-y": Fact.NOT_FIRED,
        "deploy:req-1": Fact.FIRED,
    }


def test_a_read_that_fails_or_has_no_source_is_unknown() -> None:
    heads = {"thread:p/T-a": _wait(trigger="thread q/T-gone"), "thread:p/T-b": _wait()}
    facts = _read(heads, FakeMcp(), None)
    assert facts["thread:q/T-gone"][0] is Fact.UNKNOWN
    assert facts["pr:o/r#5"] == (Fact.UNKNOWN, "no-github")


def test_two_waits_on_one_condition_read_it_once() -> None:
    gh = FakeGitHub({5: (PrResolution.CLOSED, True)})
    _read({"thread:p/T-a": _wait(), "thread:p/T-b": _wait()}, None, gh)
    assert gh.calls == 1


def test_the_reads_per_tick_are_bounded() -> None:
    heads = {f"thread:p/T-{n}": _wait(trigger=f"pr o/r#{n}") for n in range(10)}
    gh = FakeGitHub(dict.fromkeys(range(10), (PrResolution.OPEN, False)))
    found = unwoken.waits(heads, scope=SCOPE)
    facts, cursor = asyncio.run(
        unwoken.read_facts(found, mcp=None, gh=gh, timeout=TIMEOUT, limit=3)
    )
    assert len(facts) == 3
    assert gh.calls == 3
    assert cursor == 3


def test_a_capped_read_reaches_every_condition_over_the_ticks(tmp_path: Path) -> None:
    """PR #641 gate round 1: the cap must not starve the waits past it, fired or not."""
    n = unwoken.MAX_READS_PER_TICK + 1
    heads = {f"thread:p/T-{i:02}": _wait(trigger=f"pr o/r#{i}") for i in range(n)}
    last = n - 1  # sorts last: the one a fixed prefix would never read
    gh = FakeGitHub(dict.fromkeys(range(n), (PrResolution.OPEN, False)))
    gh.states[last] = (PrResolution.CLOSED, True)
    seen: set[int] = set()
    rows: dict[str, Any] = {}
    for tick in range(3):
        before = gh.calls
        rows = asyncio.run(
            unwoken.refresh(
                tmp_path,
                heads,
                scope=SCOPE,
                held=(),
                mcp=None,
                gh=gh,
                timeout=TIMEOUT,
                now=T0 + timedelta(minutes=15 * tick),
            )
        )
        assert gh.calls - before == unwoken.MAX_READS_PER_TICK
        seen |= {int(k.rsplit("#", 1)[1]) for k in gh.read_keys[before:]}
    assert seen == set(range(n))
    assert f"thread:p/T-{last:02}" in rows


def test_a_cursor_past_the_end_wraps_round() -> None:
    heads = {f"thread:p/T-{n}": _wait(trigger=f"pr o/r#{n}") for n in range(3)}
    gh = FakeGitHub(dict.fromkeys(range(3), (PrResolution.OPEN, False)))
    found = unwoken.waits(heads, scope=SCOPE)
    facts, cursor = asyncio.run(
        unwoken.read_facts(found, mcp=None, gh=gh, timeout=TIMEOUT, limit=2, start=7)
    )
    assert set(facts) == {"pr:o/r#1", "pr:o/r#2"}
    assert cursor == 0


def test_the_magickit_reads_are_reads_only() -> None:
    assert {"chatroom_get_thread", "deploy_status"} == unwoken.FACT_READ_TOOLS


# ─── The rows: when the condition started to hold ────────────────────────────────────


def _rows(
    state: dict[str, Any], heads: dict[str, Any], fact: Fact, now: datetime
) -> dict[str, Any]:
    found = unwoken.waits(heads, scope=SCOPE)
    return unwoken.update(state, found, {w.trigger.key: (fact, "merged") for w in found}, now=now)


def test_the_first_tick_that_reads_it_held_starts_the_clock_and_later_ticks_keep_it() -> None:
    heads = {"thread:p/T-a": _wait()}
    first = _rows({}, heads, Fact.FIRED, T0)
    assert first["thread:p/T-a"]["held_since"] == T0.isoformat()
    later = _rows(first, heads, Fact.FIRED, T0 + timedelta(minutes=45))
    assert later["thread:p/T-a"]["held_since"] == T0.isoformat()


def test_a_failed_read_neither_opens_nor_resets() -> None:
    heads = {"thread:p/T-a": _wait()}
    assert _rows({}, heads, Fact.UNKNOWN, T0) == {}
    held = _rows({}, heads, Fact.FIRED, T0)
    assert _rows(held, heads, Fact.UNKNOWN, T0 + timedelta(minutes=15)) == held


def test_a_condition_that_does_not_hold_has_no_row() -> None:
    held = _rows({}, {"thread:p/T-a": _wait()}, Fact.FIRED, T0)
    assert _rows(held, {"thread:p/T-a": _wait()}, Fact.NOT_FIRED, T0) == {}


def test_a_new_wait_on_the_same_thread_starts_its_own_clock() -> None:
    held = _rows({}, {"thread:p/T-a": _wait("msg-1")}, Fact.FIRED, T0)
    later = T0 + timedelta(hours=2)
    again = _rows(held, {"thread:p/T-a": _wait("msg-9")}, Fact.FIRED, later)
    assert again["thread:p/T-a"]["held_since"] == later.isoformat()
    assert again["thread:p/T-a"]["head"] == "msg-9"


def test_a_thread_that_no_longer_waits_drops_its_row() -> None:
    held = _rows({}, {"thread:p/T-a": _wait()}, Fact.FIRED, T0)
    moved = {"thread:p/T-a": {**_wait("msg-2"), "detail": "next_participant", "trigger": None}}
    assert _rows(held, moved, Fact.FIRED, T0) == {}


def test_the_rows_survive_a_save_and_a_load(tmp_path: Path) -> None:
    held = _rows({}, {"thread:p/T-a": _wait()}, Fact.FIRED, T0)
    unwoken.save_state(tmp_path, held, cursor=5)
    assert unwoken.load_state(tmp_path) == held
    assert unwoken.load_cursor(tmp_path) == 5
    (tmp_path / unwoken.STATE_FILE).write_text("{not json", encoding="utf-8")
    assert unwoken.load_state(tmp_path) == {}
    assert unwoken.load_cursor(tmp_path) == 0


def test_refresh_reads_and_saves_in_one_pass(tmp_path: Path) -> None:
    heads = {"thread:p/T-a": _wait()}
    gh = FakeGitHub({5: (PrResolution.CLOSED, True)})
    rows = asyncio.run(
        unwoken.refresh(
            tmp_path, heads, scope=SCOPE, held=(), mcp=None, gh=gh, timeout=TIMEOUT, now=T0
        )
    )
    assert rows["thread:p/T-a"]["fact"] == "merged"
    assert unwoken.load_state(tmp_path) == rows


# ─── The stop ────────────────────────────────────────────────────────────────────────


def _stops(now: datetime, head_msg: str = "msg-1") -> list[OpenStop]:
    rows = _rows({}, {"thread:p/T-a": _wait()}, Fact.FIRED, T0)
    return unwoken_stops(rows, {"thread:p/T-a": _wait(head_msg)}, now=now)


def test_a_wait_held_for_an_hour_without_a_wake_is_a_stop() -> None:
    assert _stops(T0 + timedelta(minutes=59)) == []
    (stop,) = _stops(T0 + unwoken.UNWOKEN_AFTER)
    assert stop.unit == "thread:p/T-a"
    assert stop.since == T0
    assert stop.notice_id == "thread:p/T-a@unwoken:msg-1"
    assert "BLOCKED-ON: pr o/r#5 " in stop.reason
    assert "NEXT: Heisenberg" in stop.reason
    assert "park-wake" in stop.next_action


def test_the_stop_ends_when_the_head_moves() -> None:
    assert _stops(T0 + timedelta(hours=3), head_msg="msg-2") == []


def test_the_stop_takes_the_place_of_the_ledgers_own_stop_of_that_thread() -> None:
    (early,) = _stops(T0 + timedelta(hours=2))
    ledger = OpenStop(
        notice_id="thread:p/T-a@x",
        unit="thread:p/T-a",
        since=T0 - timedelta(days=3),
        next_token="Heisenberg",
        reason="BLOCKED-ON: pr o/r#5 の待ちが期限 (72h) を超えた",
    )
    assert merge_early([ledger], [early]) == [early]


@pytest.mark.parametrize("field", ["trigger", "fact", "held_since", "wake"])
def test_the_words_name_every_field(field: str) -> None:
    rendered = one(
        "blocked_on_unwoken", trigger="pr:o/r#5", fact="merged", held_since="T0", wake="Bohr"
    )
    assert "?" not in rendered.reason + rendered.next_action
    assert "{" + field + "}" in PLAYBOOK["blocked_on_unwoken"].reason
