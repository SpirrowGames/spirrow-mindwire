"""An intended ``Gate: hold`` is its own stop, not "waiting for a re-fire" (item 2).

Design: chatroom ``spirrow-mindwire/T-stall-ledger-shows-symptoms-not-roots`` -- Bohr msg-12957
(v3) and msg-14051 (PR-C scope), Einstein's go msg-12958 / msg-14116. The hold line is read with
the auto gate's own :func:`has_gate_hold`; only its truth value is kept. The per-PR stop, its
notice id and its timing are those of ``pr_no_verdict``; the board alone bundles holds per repo.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from spirrow_mindwire.github.client import (
    HeadSummary,
    OpenPr,
    OpenPrListing,
    PrRef,
    PrResolution,
    PrState,
    ReviewInfo,
)
from spirrow_mindwire.stall_ledger.adapters import GitHubOpenPrAdapter, UnitObservation
from spirrow_mindwire.stall_ledger.board import HELD_REASON, board_rows, payload
from spirrow_mindwire.stall_ledger.notify import OpenStop
from spirrow_mindwire.stall_ledger.playbook import PLAYBOOK
from spirrow_mindwire.stall_ledger.reasons import StateFiles, explain
from spirrow_mindwire.stall_ledger.scope import LoopScope

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


class _GitHub:
    """One open PR with no review, whose body is ``body``."""

    def __init__(self, body: str | None) -> None:
        self.body = body

    async def list_open_prs(self, owner: str, repo: str) -> OpenPrListing:
        pr = OpenPr(ref=PrRef(owner, repo, 688), draft=False, head_sha="s1", created_at=T0)
        return OpenPrListing(prs=(pr,), examined=1, unrecognized=0)

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        return []

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        return PrState(
            ref=pr,
            resolution=PrResolution.OPEN,
            head_sha="s1",
            mergeable_state="clean",
            body=self.body,
        )

    async def fetch_head_summary(self, pr: PrRef) -> HeadSummary:
        return HeadSummary(head_sha="s1", head_committed_date=T0, rollup_state="SUCCESS")


def _observe(body: str | None) -> UnitObservation:
    adapter = GitHubOpenPrAdapter(_GitHub(body), "SpirrowGames", "spirrow-mindwire")  # type: ignore[arg-type]
    (obs,) = asyncio.run(adapter.fetch()).observations
    return obs


def test_hold_without_verdict_is_pr_held() -> None:
    obs = _observe("Thread: T-x\nGate: hold — experiment kept on hold\n")
    assert obs.note == "pr_held"


@pytest.mark.parametrize(
    "body", ["Thread: T-x\nGate: holdx\n", "Thread: T-x\n> Gate: hold\n", "", None]
)
def test_no_hold_line_stays_pr_no_verdict(body: str | None) -> None:
    assert _observe(body).note == "pr_no_verdict"


def test_removing_the_hold_returns_to_pr_no_verdict_on_the_next_tick() -> None:
    held = _observe("Gate: hold\n")
    released = _observe("Thread: T-x\n")
    assert (held.note, released.note) == ("pr_held", "pr_no_verdict")


def test_notice_timing_and_identity_match_pr_no_verdict() -> None:
    held = _observe("Gate: hold\n")
    plain = _observe("")
    assert held.unit == plain.unit  # the notice id is <unit>@<epoch>: same unit, same id
    assert held.needs_actor is plain.needs_actor is True
    assert held.n == plain.n
    assert held.motion == plain.motion


def test_hold_keeps_only_the_truth_value() -> None:
    obs = _observe("Gate: hold secret-ish words\n")
    assert "secret-ish" not in repr(obs)


def test_playbook_names_the_release_step() -> None:
    play = PLAYBOOK["pr_held"]
    assert "Gate: hold" in play.action
    assert "auto gate の再評価" in play.action


def _held_stop(
    number: int, since: datetime, repo: str = "SpirrowGames/spirrow-mindwire"
) -> OpenStop:
    unit = f"pr:{repo}#{number}"
    diagnosis = explain(
        unit,
        evidence={"note": "pr_held"},
        heads={},
        files=StateFiles({}, {}, {}, {}, {}),
        scope=LoopScope((), ()),
        now=NOW,
    )
    assert diagnosis.causes == ("pr_held",)
    return OpenStop(
        notice_id=f"{unit}@x",
        unit=unit,
        since=since,
        next_token=None,
        reason=diagnosis.reason,
        next_action=diagnosis.next_action,
        causes=diagnosis.causes,
    )


def test_board_bundles_held_prs_per_repo() -> None:
    other = OpenStop(
        notice_id="thread:p/T-a@x",
        unit="thread:p/T-a",
        since=T0 + timedelta(days=1),
        next_token="Bohr",
        reason="r",
        next_action="a",
        causes=("x",),
    )
    stops = [
        _held_stop(697, T0),
        other,
        _held_stop(688, T0 + timedelta(days=3)),
        _held_stop(708, T0 + timedelta(days=5)),
        _held_stop(5, T0 + timedelta(days=2), repo="SpirrowGames/spirrow-magickit"),
    ]
    rows = board_rows(stops, now=NOW)
    assert [r["unit"] for r in rows] == [
        "pr-held:SpirrowGames/spirrow-mindwire",
        "thread:p/T-a",
        "pr-held:SpirrowGames/spirrow-magickit",
    ]
    mindwire = rows[0]
    assert mindwire["since"] == "2026-12-01T00:00:00Z"  # the earliest member's since
    assert mindwire["reason"] == (
        f"{HELD_REASON}: #688 (停止から 16 日)、#697 (停止から 19 日)、#708 (停止から 14 日)"
    )
    assert mindwire["next"] is None
    assert "Gate: hold" in mindwire["next_action"]
    assert payload(stops, {}, now=NOW)["stops"] == rows


def test_a_stop_with_another_cause_is_not_bundled() -> None:
    stop = _held_stop(1, T0)
    mixed = OpenStop(
        notice_id=stop.notice_id,
        unit=stop.unit,
        since=stop.since,
        next_token=None,
        reason=stop.reason,
        next_action=stop.next_action,
        causes=("pr_no_verdict",),
    )
    assert [r["unit"] for r in board_rows([mixed], now=NOW)] == [stop.unit]
