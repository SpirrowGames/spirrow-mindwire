"""SC-5 (spec/process/evidence.yaml): the stall-ledger path a repeated in-pass skip relies on.

Thread T-conductor-owns-thread-state-machine, turn C37 (msg-14711 / msg-14713). The C36 read
(msg-14710) found three gaps in the existing tests; one test each:

* the threshold is strict (``>``): exactly N of silence is not stalled;
* a head push (``HEAD_PUSH`` motion) moves the clock, like a review does;
* a ``pr_no_verdict`` PR goes from silence past N to a stalled record to a first notice.
"""

from __future__ import annotations

import asyncio
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from spirrow_mindwire.github.client import (
    HeadSummary,
    OpenPr,
    OpenPrListing,
    PrRef,
    PrResolution,
    PrState,
    ReviewInfo,
)
from spirrow_mindwire.stall_ledger import N_THRESHOLDS, UnitKind, stalled
from spirrow_mindwire.stall_ledger.adapters import GitHubOpenPrAdapter, build_pr_observation
from spirrow_mindwire.stall_ledger.driver import TickPaths, last_participant_motion_at, run_tick
from spirrow_mindwire.stall_ledger.notify import NoticeState, open_stops, plan
from spirrow_mindwire.stall_ledger.reasons import StateFiles
from spirrow_mindwire.stall_ledger.scope import LoopScope

N = N_THRESHOLDS["pr_with_verdict"]
CREATED = datetime(2026, 9, 1, tzinfo=UTC)
PUSHED = CREATED + timedelta(hours=1)


def test_exactly_n_of_silence_is_not_stalled() -> None:
    """``stalled`` is ``now - motion > n``: the boundary itself stays not stalled."""
    now = datetime(2026, 9, 30, 12, tzinfo=UTC)
    assert stalled(UnitKind.PR, now - N, now, True, N) is False
    assert stalled(UnitKind.PR, now - N - timedelta(seconds=1), now, True, N) is True


def test_a_head_push_moves_the_clock() -> None:
    """With no review at all, the newest motion is the head push, not the PR's creation."""
    pr = OpenPr(ref=PrRef("o", "r", 1), draft=False, head_sha="H", created_at=CREATED)
    obs = build_pr_observation(
        pr=pr,
        head_sha="H",
        reviews=[],
        mergeable_state="clean",
        head_committed_at=PUSHED,
        ci_definitive=False,
    )
    assert obs.note == "pr_no_verdict"
    assert last_participant_motion_at(obs) == PUSHED
    later = PUSHED + timedelta(hours=5)
    pushed_again = build_pr_observation(
        pr=pr,
        head_sha="H2",
        reviews=[],
        mergeable_state="clean",
        head_committed_at=later,
        ci_definitive=False,
    )
    assert last_participant_motion_at(pushed_again) == later
    # Past N from the first push, but within N of the second: the push reset the clock.
    now = PUSHED + N + timedelta(hours=1)
    assert stalled(UnitKind.PR, last_participant_motion_at(obs), now, True, N) is True
    assert stalled(UnitKind.PR, last_participant_motion_at(pushed_again), now, True, N) is False


class _OneNoVerdictPr:
    """One open PR, readable, no review on any head."""

    async def list_open_prs(self, owner: str, repo: str) -> OpenPrListing:
        pr = OpenPr(ref=PrRef(owner, repo, 1), draft=False, head_sha="H", created_at=CREATED)
        return OpenPrListing(prs=(pr,), examined=1, unrecognized=0)

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        return []

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        return PrState(ref=pr, resolution=PrResolution.OPEN, head_sha="H", mergeable_state="clean")

    async def fetch_head_summary(self, pr: PrRef) -> HeadSummary:
        return HeadSummary(head_sha="H", head_committed_date=PUSHED, rollup_state=None)


def _tick(state: Path, now: datetime) -> Any:
    adapter = GitHubOpenPrAdapter(_OneNoVerdictPr(), "o", "r")  # type: ignore[arg-type]
    return asyncio.run(
        run_tick(
            paths=TickPaths(state_dir=state), adapters=[adapter], now=lambda: now, out=io.StringIO()
        )
    )


def test_pr_no_verdict_goes_stalled_then_first_notice(tmp_path: Path) -> None:
    state = tmp_path / "state"
    assert _tick(state, PUSHED + N).counters.opened == 0  # exactly N: not yet
    now = PUSHED + N + timedelta(minutes=1)
    assert _tick(state, now).counters.opened == 1
    envelope = json.loads((state / "stall-ledger.json").read_text(encoding="utf-8"))
    (record,) = envelope["records"].values()
    assert record["evidence"]["note"] == "pr_no_verdict"
    stops = open_stops(
        envelope, files=StateFiles({}, {}, {}, {}, {}), scope=LoopScope((), ()), now=now
    )
    (stop,) = stops
    assert stop.unit == "pr:o/r#1"
    assert stop.since == PUSHED
    p = plan(stops, state=NoticeState(), failing_sources={}, now=now)
    assert [s.notice_id for s in p.first] == [stop.notice_id]
    assert p.reminders == [] and p.blind == []


class _FlakyReviews(_OneNoVerdictPr):
    """The same PR; its review read fails while ``down`` (the ledger's side of 8-READ)."""

    def __init__(self) -> None:
        self.down = False

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        if self.down:
            from spirrow_mindwire.github.client import GitHubHTTPError

            raise GitHubHTTPError("503")
        return []


def _tick_on(state: Path, source: Any, now: datetime) -> tuple[Any, list[dict[str, Any]]]:
    out = io.StringIO()
    adapter = GitHubOpenPrAdapter(source, "o", "r")
    outcome = asyncio.run(
        run_tick(paths=TickPaths(state_dir=state), adapters=[adapter], now=lambda: now, out=out)
    )
    lines = [json.loads(raw) for raw in out.getvalue().splitlines() if raw.strip()]
    return outcome, lines


def test_alternating_review_reads_carry_the_clock_and_stall_on_the_first_read_past_n(
    tmp_path: Path,
) -> None:
    """SC-5 8-READ, ledger side (msg-14773): an unread tick carries the unit, nothing resets
    the clock, and the first readable tick past N opens the stalled record."""
    state = tmp_path / "state"
    gh = _FlakyReviews()
    plan_ = [
        (timedelta(hours=1), False),
        (timedelta(hours=6), True),
        (timedelta(hours=11), False),
        (N + timedelta(minutes=30), True),  # past N, but unread: nothing opens
        (N + timedelta(hours=1), False),  # first readable tick past N
    ]
    opened = []
    for offset, down in plan_:
        gh.down = down
        outcome, _lines = _tick_on(state, gh, PUSHED + offset)
        opened.append(outcome.counters.opened)
    assert opened == [0, 0, 0, 0, 1]
    envelope = json.loads((state / "stall-ledger.json").read_text(encoding="utf-8"))
    (record,) = envelope["records"].values()
    assert record["evidence"]["motion_at_open"].startswith(PUSHED.strftime("%Y-%m-%dT%H:%M"))


def _tick_cli() -> Any:
    import importlib.util
    import sys

    path = Path(__file__).resolve().parent.parent / "scripts" / "stall_ledger_tick.py"
    spec = importlib.util.spec_from_file_location("_sc5_tick", path)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cli
    spec.loader.exec_module(cli)
    return cli


def test_unread_pr_reaches_the_first_blind_notice_through_the_tick_output(
    tmp_path: Path,
) -> None:
    """SC-5 blind end to end (msg-14773 / msg-14774 adv.6): the tick's own heartbeat ->
    ``partial`` failing source -> the same source's failing_since kept across ticks -> the
    first blind notice at 1h. No hand-built blind state."""
    cli = _tick_cli()
    from spirrow_mindwire.stall_ledger.notify import SOURCE_BLIND_AFTER, apply_delivered

    state_dir = tmp_path / "state"
    gh = _FlakyReviews()
    gh.down = True
    notice = NoticeState()
    t0 = PUSHED + timedelta(hours=2)
    seen: list[list[str]] = []
    for offset in (timedelta(0), timedelta(minutes=30), SOURCE_BLIND_AFTER):
        now = t0 + offset
        _outcome, lines = _tick_on(state_dir, gh, now)
        failing = cli._failing_sources(lines, None)
        assert failing == {"github:o/r": "partial: 1 of 1 unreadable"}
        p = plan([], state=notice, failing_sources=failing, now=now)
        seen.append([name for name, _o, _s in p.blind])
        apply_delivered(notice, p, p.messages, stops=[], failing_sources=failing, now=now)
    assert seen == [[], [], ["github:o/r"]]
    assert notice.sources["github:o/r"]["failing_since"].startswith(t0.strftime("%Y-%m-%dT%H:%M"))
