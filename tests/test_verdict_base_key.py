"""R6 keyed by (head, base) — T-enforce-develop-branch-flow-all-repos S2 (design v0.2 Obj-1-1,
kept through v0.8; Einstein go msg-11673).

A verdict reviews a head's diff against a base. The verdict relay names that base in a marker,
and R6 counts a verdict only on the base the PR has now: a PR moved from main to develop is
reviewed again. A relay with no marker (every relay written before this change) matches no base.
"""

from __future__ import annotations

from typing import Any

import pytest

from spirrow_mindwire.conductor.gate_records import (
    RelayRoute,
    is_merge_self_relay,
    is_merge_wait_relay,
    render_relay_heading,
    render_verdict_base_marker,
    verdict_base,
    verdict_heads,
    verdict_heads_on_base,
)
from spirrow_mindwire.github.client import CiState, PrRef, ReviewEvent
from spirrow_mindwire.naysayer.pr_review import PrReviewOutcome
from spirrow_mindwire.orchestrator import PrReviewOrchestrator

_PR = "o/r#7"
_HEAD = "703b836737f29fe0f4139d86d2d02077c662ce5f"


def _relay(base: str | None, head: str = _HEAD) -> str:
    marker = f"{render_verdict_base_marker(base)}\n\n" if base else ""
    return (
        f"{render_relay_heading(_PR, head)}\n\nVERDICT: APPROVE (ci=success)\n\n"
        f"{marker}critique\n\nNEXT: human"
    )


def test_marker_round_trips() -> None:
    assert verdict_base(_relay("develop")) == "develop"
    assert verdict_base(_relay(None)) is None


def test_two_disagreeing_markers_name_no_base() -> None:
    body = _relay("develop") + "\n\n" + render_verdict_base_marker("main")
    assert verdict_base(body) is None


def test_a_verdict_counts_only_on_its_own_base() -> None:
    bodies = [_relay("main")]
    assert verdict_heads(bodies) == {_HEAD}
    assert verdict_heads_on_base(bodies, "main") == {_HEAD}
    assert verdict_heads_on_base(bodies, "develop") == frozenset()


def test_an_unmarked_verdict_matches_no_base() -> None:
    bodies = [_relay(None)]
    assert verdict_heads_on_base(bodies, "main") == frozenset()
    assert verdict_heads_on_base(bodies, "develop") == frozenset()


def test_an_unread_base_counts_nothing() -> None:
    assert verdict_heads_on_base([_relay("develop")], None) == frozenset()


def test_marker_is_not_a_quoted_line() -> None:
    # Only a whole line counts, so a marker quoted inside prose is not read as one.
    body = _relay(None) + "\n\nsee `" + render_verdict_base_marker("develop") + "`"
    assert verdict_base(body) is None


# ---- the writer --------------------------------------------------------------------------- #


class _ThreadMcp:
    def __init__(self) -> None:
        self.posts: list[dict[str, Any]] = []

    async def call_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "chatroom_post_message":
            self.posts.append(args)
            return {"msg_id": f"msg-{len(self.posts)}"}
        return {"messages": []}


class _BaseDriver:
    def __init__(self, base: str | Exception) -> None:
        self._base = base
        self.reads: list[PrRef] = []

    async def fetch_pr_base_ref(self, pr: PrRef) -> str:
        self.reads.append(pr)
        if isinstance(self._base, Exception):
            raise self._base
        return self._base


def _outcome(base_ref: str | None, head: str | None = _HEAD) -> PrReviewOutcome:
    return PrReviewOutcome(
        verdict=ReviewEvent.REQUEST_CHANGES,
        body="critique",
        ci_state=CiState.SUCCESS,
        head_sha=head,
        base_ref=base_ref,
    )


async def _post(outcome: PrReviewOutcome, driver: _BaseDriver) -> str:
    mcp = _ThreadMcp()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    relay = await orch._post_design_relay(
        project="p", design_thread="T-x", pr_ref=_PR, outcome=outcome, implementer="H"
    )
    return str(relay["content"])


@pytest.mark.anyio
async def test_relay_names_the_base_the_gate_read() -> None:
    driver = _BaseDriver(AssertionError("not read again"))
    assert verdict_base(await _post(_outcome("develop"), driver)) == "develop"
    assert driver.reads == []


@pytest.mark.anyio
async def test_relay_marks_the_reviewed_base_not_the_moved_one() -> None:
    # Einstein msg-11965 Obj-1-1: reviewed against main, the PR then moved to develop before the
    # relay. The marker names main (what was reviewed) and the relay never reads the base again,
    # so on develop the verdict does not count and the gate fires again for the same head.
    driver = _BaseDriver("develop")
    body = await _post(_outcome("main"), driver)
    assert verdict_base(body) == "main"
    assert driver.reads == []
    assert verdict_heads_on_base([body], "develop") == frozenset()
    assert verdict_heads_on_base([body], "main") == {_HEAD}


@pytest.mark.anyio
async def test_a_review_without_its_base_writes_no_marker() -> None:
    # A review that did not capture its base (replay, head-unchanged skip) writes no marker and
    # does not read one at relay time, so admission never reuses it.
    driver = _BaseDriver("main")
    body = await _post(_outcome(None), driver)
    assert verdict_base(body) is None
    assert driver.reads == []
    assert verdict_heads_on_base([body], "main") == frozenset()


def _approve(base_ref: str | None) -> PrReviewOutcome:
    return PrReviewOutcome(
        verdict=ReviewEvent.APPROVE,
        body="ok",
        ci_state=CiState.SUCCESS,
        head_sha=_HEAD,
        base_ref=base_ref,
    )


async def _relay_of(outcome: PrReviewOutcome, driver: _BaseDriver) -> dict[str, Any]:
    orch = PrReviewOrchestrator(_ThreadMcp(), driver=driver)  # type: ignore[arg-type]
    return await orch._post_design_relay(
        project="p", design_thread="T-x", pr_ref=_PR, outcome=outcome, implementer="H"
    )


@pytest.mark.anyio
async def test_retargeted_approve_reviewed_on_main_never_merges() -> None:
    # PR #693 gate round 1 Obj-1: a green APPROVE reviewed against main, the PR then retargeted
    # to develop before the relay. The route is decided on the reviewed base (main), so the
    # relay is the merge wait, carries no MERGE-SELF line, and never reads the moved base.
    driver = _BaseDriver("develop")
    relay = await _relay_of(_approve("main"), driver)
    body = str(relay["content"])
    assert relay["route"] is RelayRoute.HUMAN
    assert is_merge_wait_relay(body)
    assert not is_merge_self_relay(body)
    assert driver.reads == []
    assert verdict_base(body) == "main"


@pytest.mark.anyio
@pytest.mark.parametrize("current_base", ["develop", "main"])
async def test_approve_without_captured_base_never_merges(current_base: str) -> None:
    # A replayed / head-unchanged-skip APPROVE captured no base. It is never merged, even when
    # the PR's base is develop now: the relay does not read the base, routes to the merge wait,
    # and writes no marker, so admission reading the base never reuses the verdict.
    driver = _BaseDriver(current_base)
    relay = await _relay_of(_approve(None), driver)
    body = str(relay["content"])
    assert relay["route"] is RelayRoute.HUMAN
    assert not is_merge_self_relay(body)
    assert driver.reads == []
    assert verdict_base(body) is None
    assert verdict_heads_on_base([body], current_base) == frozenset()


@pytest.mark.anyio
async def test_approve_on_the_captured_develop_base_still_merges() -> None:
    driver = _BaseDriver(AssertionError("not read"))
    relay = await _relay_of(_approve("develop"), driver)
    assert relay["route"] is RelayRoute.MERGE
    assert is_merge_self_relay(str(relay["content"]))
    assert verdict_base(str(relay["content"])) == "develop"


@pytest.mark.anyio
async def test_an_unread_base_writes_no_marker() -> None:
    driver = _BaseDriver(RuntimeError("github down"))
    assert verdict_base(await _post(_outcome(None), driver)) is None


@pytest.mark.anyio
async def test_no_head_no_marker_and_no_read() -> None:
    driver = _BaseDriver("develop")
    assert verdict_base(await _post(_outcome(None, head=None), driver)) is None
    assert driver.reads == []
