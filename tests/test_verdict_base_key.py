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
    MERGE_SELF_INSTRUCTION,
    MERGE_SELF_MARK,
    RelayRoute,
    advisory_promotion_route,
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


async def _relay_dict(outcome: PrReviewOutcome, driver: _BaseDriver) -> dict[str, Any]:
    mcp = _ThreadMcp()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    return await orch._post_design_relay(
        project="p", design_thread="T-x", pr_ref=_PR, outcome=outcome, implementer="H"
    )


@pytest.mark.anyio
async def test_approve_on_the_reviewed_develop_base_merges() -> None:
    # The current base is read once, as a check that the reviewed base still stands.
    driver = _BaseDriver("develop")
    relay = await _relay_dict(_approve("develop"), driver)
    assert relay["route"] is RelayRoute.MERGE
    assert MERGE_SELF_MARK in str(relay["content"])
    assert len(driver.reads) == 1


@pytest.mark.anyio
async def test_approve_retargeted_to_main_never_merges() -> None:
    # PR #693 gate round 2 Obj-1: a green APPROVE reviewed against develop, the PR then
    # retargeted to main before the relay. The current-base check drops MERGE to the merge wait;
    # the marker still names develop, so admission on main does not reuse the verdict.
    driver = _BaseDriver("main")
    relay = await _relay_dict(_approve("develop"), driver)
    body = str(relay["content"])
    assert relay["route"] is RelayRoute.HUMAN
    assert MERGE_SELF_MARK not in body
    assert "MERGE-WAIT" in body
    assert verdict_base(body) == "develop"
    assert verdict_heads_on_base([body], "main") == frozenset()


@pytest.mark.anyio
async def test_unreadable_current_base_never_merges() -> None:
    # A current base that cannot be read is not evidence the reviewed base still stands.
    driver = _BaseDriver(RuntimeError("github down"))
    relay = await _relay_dict(_approve("develop"), driver)
    assert relay["route"] is RelayRoute.HUMAN
    assert MERGE_SELF_MARK not in str(relay["content"])


def test_merge_self_procedure_rechecks_the_base_before_merging() -> None:
    # PR #693 gate round 2 Obj-1, the last window: between the relay and the merge the PR can
    # still be retargeted, so the implementer's step 1 reads baseRefName and returns a moved
    # base to the gate, and the re-query in step 3 reads it again before any retry.
    assert "--json state,headRefOid,baseRefName,mergeCommit" in MERGE_SELF_INSTRUCTION
    assert "baseRefName が develop でない (base が" in MERGE_SELF_INSTRUCTION
    assert "state、headRefOid、baseRefName を読む" in MERGE_SELF_INSTRUCTION


@pytest.mark.anyio
async def test_retargeted_approve_never_reaches_merge_self() -> None:
    # PR #693 gate round 1 Obj-1: a green APPROVE reviewed against main, the PR then retargeted
    # to develop before the relay. The route follows the reviewed base (main), so no MERGE-SELF
    # is written and nothing reads the base again; the marker names main, so admission does not
    # reuse the verdict on develop.
    driver = _BaseDriver("develop")
    relay = await _relay_dict(_approve("main"), driver)
    body = str(relay["content"])
    assert relay["route"] is RelayRoute.HUMAN
    assert MERGE_SELF_MARK not in body
    assert driver.reads == []
    assert verdict_base(body) == "main"
    assert verdict_heads_on_base([body], "develop") == frozenset()


@pytest.mark.anyio
async def test_approve_without_captured_base_never_merges() -> None:
    # An APPROVE whose review did not capture its base (replay, head-unchanged skip) is routed
    # as an unread base: the merge wait, never MERGE, even when the PR is on develop now. It
    # carries no marker, so the next nomination is reviewed afresh.
    driver = _BaseDriver("develop")
    relay = await _relay_dict(_approve(None), driver)
    body = str(relay["content"])
    assert relay["route"] is RelayRoute.HUMAN
    assert MERGE_SELF_MARK not in body
    assert driver.reads == []
    assert verdict_base(body) is None
    assert verdict_heads_on_base([body], "develop") == frozenset()


def _advisory_relay(base: str | None) -> str:
    marker = f"{render_verdict_base_marker(base)}\n\n" if base else ""
    objections = '<!-- mindwire:objections v1 -->\n[{"class":"docs","where":"a","evidence":"b"}]'
    return (
        f"{render_relay_heading(_PR, _HEAD)}\n\nVERDICT: APPROVE (ci=success)\n\n"
        f"{marker}{objections}\n\nNEXT: H"
    )


def test_promotion_merges_only_on_the_reviewed_base() -> None:
    # PR #693 gate round 1 Obj-1, the R6 promotion path: the current base authorizes MERGE only
    # when it equals the base the promoted verdict was reviewed against.
    assert (
        advisory_promotion_route(_advisory_relay("develop"), "H", "develop", CiState.SUCCESS)
        is RelayRoute.MERGE
    )
    assert (
        advisory_promotion_route(_advisory_relay("main"), "H", "develop", CiState.SUCCESS)
        is RelayRoute.HUMAN
    )
    assert (
        advisory_promotion_route(_advisory_relay(None), "H", "develop", CiState.SUCCESS)
        is RelayRoute.HUMAN
    )


@pytest.mark.anyio
async def test_an_unread_base_writes_no_marker() -> None:
    driver = _BaseDriver(RuntimeError("github down"))
    assert verdict_base(await _post(_outcome(None), driver)) is None


@pytest.mark.anyio
async def test_no_head_no_marker_and_no_read() -> None:
    driver = _BaseDriver("develop")
    assert verdict_base(await _post(_outcome(None, head=None), driver)) is None
    assert driver.reads == []
