"""U3' (T-tier-c-admission-gate, Bohr msg-4774 / msg-4776, Einstein go): verdict-relay routing.

The route after a PR-gate verdict is decided once, by
:func:`~spirrow_mindwire.conductor.gate_records.decide_relay_route`, called once from
``PrReviewOrchestrator._post_design_relay``. These tests pin the msg-4774 table (tests 1-6),
the implementer instruction (test 8) and the pure function (test 9). Tests 7 and 10 — the
conductor's fail-safe and its obedience to the relay's ``route`` — live next to the other
PR-gate conductor tests in ``tests/test_conductor_core.py``.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from typing import Any

import pytest

from spirrow_mindwire.conductor.gate_records import (
    ADVISORY_SELF_TRIAGE_INSTRUCTION,
    AUTO_MERGE_BASES,
    MERGE_SELF_INSTRUCTION,
    MERGE_SELF_MARK,
    MERGE_WAIT_LINE,
    RELAY_AUTHOR,
    RelayRoute,
    decide_relay_route,
    is_merge_self_relay,
    is_merge_wait_relay,
    prior_advisory_approvals,
    render_merge_self_line,
    render_relay_heading,
    verdict_base,
)
from spirrow_mindwire.conductor.handoff import parse_next_token
from spirrow_mindwire.github.client import CiState, PrRef, ReviewEvent
from spirrow_mindwire.github.reviews import parse_verdict_footer
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.naysayer.pr_review import (
    ObjectionParse,
    PrReviewOutcome,
    parse_objections,
)
from spirrow_mindwire.naysayer.principles import objection_classes
from spirrow_mindwire.orchestrator import PrReviewOrchestrator
from spirrow_mindwire.pr_event_advance.decide import read_relay_tail
from spirrow_mindwire.tier_c_admission_gate import ADMIT_LABELS, require_admitted

_PR = "o/r#7"
_DESIGN = "T-some-design-thread"
_IMPL = "Heisenberg"
_SENTINEL = "<!-- mindwire:objections v1 -->"


def _advisory_class() -> str:
    return next(name for name, entry in objection_classes().items() if not entry.blocks)


def _blocking_class() -> str:
    return next(name for name, entry in objection_classes().items() if entry.blocks)


_ADVISORY = json.dumps(
    [{"class": _advisory_class(), "where": "src/y.py:7", "evidence": "reads oddly"}]
)
_BLOCKING = json.dumps([{"class": _blocking_class(), "where": "src/x.py:4", "evidence": "n is 0"}])


def _outcome(
    event: ReviewEvent,
    objections: str | None,
    head: str | None,
    *,
    base_ref: str | None = "main",
    ci: CiState = CiState.SUCCESS,
) -> PrReviewOutcome:
    """A critique shaped like production's: prose, objection block, verdict, verdict footer.

    ``base_ref`` defaults to ``main``, so the msg-4774 tests below stay the main-bound regression
    they were written as (T-gate-relay-routes-develop-approvals-to-human msg-7584 #6)."""
    parts = ["critique prose"]
    if objections is not None:
        parts.append(f"{_SENTINEL}\n{objections}")
    parts.append(f"VERDICT: {event.value}")
    parts.append(f"<!-- mindwire:verdict head_sha={head} event={event.value} -->")
    return PrReviewOutcome(
        verdict=event, body="\n\n".join(parts), ci_state=ci, head_sha=head, base_ref=base_ref
    )


class _ThreadMcp:
    """A design thread that remembers what is posted into it, so relays accumulate history."""

    def __init__(self, *, fail_read: bool = False) -> None:
        self.messages: list[dict[str, Any]] = []
        self.calls: list[str] = []
        self._fail_read = fail_read

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append(name)
        if name == "chatroom_get_thread":
            if self._fail_read:
                raise MagickitMcpError("transport down")
            return {"thread": {"title": "design"}, "messages": list(self.messages)}
        if name == "chatroom_post_message":
            msg_id = f"msg-{len(self.messages) + 1}"
            self.messages.append(
                {"msg_id": msg_id, "author": arguments["author"], "content": arguments["content"]}
            )
            return {"msg": {"msg_id": msg_id}}
        raise AssertionError(f"unexpected tool {name}")


class _NoDriver:
    async def aclose(self) -> None:  # pragma: no cover - never reached
        return None


async def _relay(
    mcp: _ThreadMcp, outcome: PrReviewOutcome, implementer: str | None = _IMPL
) -> dict[str, Any]:
    orch = PrReviewOrchestrator(mcp, driver=_NoDriver())  # type: ignore[arg-type]
    return await orch._post_design_relay(
        project="p",
        design_thread=_DESIGN,
        pr_ref=_PR,
        outcome=outcome,
        implementer=implementer,
    )


# ---- tests 1-6: the msg-4774 table through the production relay writer ----------------------- #


@pytest.mark.anyio
async def test_1_approve_without_advisory_stops_at_human_as_merge_wait() -> None:
    mcp = _ThreadMcp()
    relay = await _relay(mcp, _outcome(ReviewEvent.APPROVE, "[]", "aaaaaaa1"))
    assert relay["route"] is RelayRoute.HUMAN
    assert relay["content"].endswith(f"{MERGE_WAIT_LINE}\nNEXT: human")
    assert is_merge_wait_relay(relay["content"])
    # msg-4361: a merge is not a Tier-C escalation, so the relay carries no TIER-C line.
    assert not any(ln.startswith("TIER-C:") for ln in relay["content"].splitlines())
    assert ADVISORY_SELF_TRIAGE_INSTRUCTION not in relay["content"]
    # No history read: it could not change the answer.
    assert "chatroom_get_thread" not in mcp.calls


@pytest.mark.anyio
async def test_2_first_advisory_approve_goes_to_implementer() -> None:
    mcp = _ThreadMcp()
    relay = await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1"))
    assert relay["route"] is RelayRoute.IMPLEMENTER
    assert parse_next_token(relay["content"]) == _IMPL


@pytest.mark.anyio
async def test_3_request_changes_then_fix_then_advisory_goes_to_implementer() -> None:
    # Einstein msg-4773: a prior REQUEST_CHANGES relay must not count as a prior advisory.
    mcp = _ThreadMcp()
    first = await _relay(mcp, _outcome(ReviewEvent.REQUEST_CHANGES, _BLOCKING, "aaaaaaa1"))
    assert first["route"] is RelayRoute.IMPLEMENTER
    second = await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "bbbbbbb2"))
    assert second["route"] is RelayRoute.IMPLEMENTER
    assert parse_next_token(second["content"]) == _IMPL


@pytest.mark.anyio
async def test_4_second_advisory_approve_stops_at_human() -> None:
    mcp = _ThreadMcp()
    first = await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1"))
    assert first["route"] is RelayRoute.IMPLEMENTER
    second = await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "bbbbbbb2"))
    assert second["route"] is RelayRoute.HUMAN
    assert second["content"].endswith(f"{MERGE_WAIT_LINE}\nNEXT: human")
    assert ADVISORY_SELF_TRIAGE_INSTRUCTION not in second["content"]


@pytest.mark.anyio
async def test_5_advisory_then_request_changes_then_advisory_stops_at_human() -> None:
    # The count stays at 1 across an intervening REQUEST_CHANGES.
    mcp = _ThreadMcp()
    await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1"))
    rc = await _relay(mcp, _outcome(ReviewEvent.REQUEST_CHANGES, _BLOCKING, "bbbbbbb2"))
    assert rc["route"] is RelayRoute.IMPLEMENTER
    third = await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "ccccccc3"))
    assert third["route"] is RelayRoute.HUMAN


@pytest.mark.anyio
async def test_6_missing_objections_stops_at_human() -> None:
    mcp = _ThreadMcp()
    relay = await _relay(mcp, _outcome(ReviewEvent.APPROVE, None, "aaaaaaa1"))
    assert relay["route"] is RelayRoute.HUMAN
    assert parse_objections(relay["content"]).status is ObjectionParse.MISSING


# ---- test 8: the implementer instruction appears on exactly one route ------------------------ #


@pytest.mark.anyio
async def test_8_instruction_only_on_first_advisory_implementer_relay() -> None:
    mcp = _ThreadMcp()
    adv = await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1"))
    body: str = adv["content"]
    assert ADVISORY_SELF_TRIAGE_INSTRUCTION in body
    # Placed directly above the NEXT: line.
    assert body.endswith(f"{ADVISORY_SELF_TRIAGE_INSTRUCTION}\n\nNEXT: {_IMPL}")
    for other in (
        await _relay(_ThreadMcp(), _outcome(ReviewEvent.REQUEST_CHANGES, _BLOCKING, "bbbbbbb2")),
        await _relay(_ThreadMcp(), _outcome(ReviewEvent.APPROVE, "[]", "ccccccc3")),
        await _relay(_ThreadMcp(), _outcome(ReviewEvent.APPROVE, None, "ddddddd4")),
        await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "eeeeeee5")),  # 2nd
    ):
        assert ADVISORY_SELF_TRIAGE_INSTRUCTION not in other["content"]


@pytest.mark.anyio
async def test_relay_framing_does_not_change_what_the_body_parses_as() -> None:
    # prior_advisory_approvals re-parses relay BODIES; the heading, VERDICT line, instruction and
    # NEXT line must not change the objection parse relative to the critique itself.
    for objections in (_ADVISORY, "[]", None):
        outcome = _outcome(ReviewEvent.APPROVE, objections, "aaaaaaa1")
        relay = await _relay(_ThreadMcp(), outcome)
        assert parse_objections(relay["content"]).status is parse_objections(outcome.body).status


@pytest.mark.anyio
async def test_unreadable_history_fails_to_human() -> None:
    mcp = _ThreadMcp(fail_read=True)
    relay = await _relay(mcp, _outcome(ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1"))
    assert relay["route"] is RelayRoute.HUMAN


@pytest.mark.anyio
async def test_no_implementer_fails_to_human() -> None:
    relay = await _relay(
        _ThreadMcp(), _outcome(ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1"), implementer=None
    )
    assert relay["route"] is RelayRoute.HUMAN
    rc = await _relay(
        _ThreadMcp(),
        _outcome(ReviewEvent.REQUEST_CHANGES, _BLOCKING, "aaaaaaa1"),
        implementer=None,
    )
    assert rc["route"] is RelayRoute.HUMAN
    assert not is_merge_wait_relay(rc["content"])  # not a merge wait


# ---- test 9: the pure function, every row ---------------------------------------------------- #


@pytest.mark.parametrize(
    ("verdict", "objections", "prior", "implementer", "expected"),
    [
        (ReviewEvent.REQUEST_CHANGES, ObjectionParse.OK, 0, _IMPL, RelayRoute.IMPLEMENTER),
        (ReviewEvent.REQUEST_CHANGES, ObjectionParse.MISSING, 3, _IMPL, RelayRoute.IMPLEMENTER),
        (ReviewEvent.REQUEST_CHANGES, ObjectionParse.OK, 0, None, RelayRoute.HUMAN),
        (ReviewEvent.APPROVE, ObjectionParse.EMPTY, 0, _IMPL, RelayRoute.HUMAN),
        (ReviewEvent.APPROVE, ObjectionParse.MISSING, 0, _IMPL, RelayRoute.HUMAN),
        (ReviewEvent.APPROVE, ObjectionParse.OK, 0, _IMPL, RelayRoute.IMPLEMENTER),
        (ReviewEvent.APPROVE, ObjectionParse.UNKNOWN, 0, _IMPL, RelayRoute.IMPLEMENTER),
        (ReviewEvent.APPROVE, ObjectionParse.NO_EVIDENCE, 0, _IMPL, RelayRoute.IMPLEMENTER),
        (ReviewEvent.APPROVE, ObjectionParse.OK, 1, _IMPL, RelayRoute.HUMAN),
        (ReviewEvent.APPROVE, ObjectionParse.OK, 5, _IMPL, RelayRoute.HUMAN),
        (ReviewEvent.APPROVE, ObjectionParse.OK, None, _IMPL, RelayRoute.HUMAN),
        (ReviewEvent.APPROVE, ObjectionParse.OK, 0, None, RelayRoute.HUMAN),
        (ReviewEvent.APPROVE, ObjectionParse.OK, 0, "", RelayRoute.HUMAN),
        (ReviewEvent.COMMENT, ObjectionParse.OK, 0, _IMPL, RelayRoute.HUMAN),
        (ReviewEvent.COMMENT, ObjectionParse.EMPTY, 0, _IMPL, RelayRoute.HUMAN),
    ],
)
def test_9_decide_relay_route_table(
    verdict: ReviewEvent,
    objections: ObjectionParse,
    prior: int | None,
    implementer: str | None,
    expected: RelayRoute,
) -> None:
    assert decide_relay_route(verdict, objections, prior, implementer) is expected


# ---- the counter ---------------------------------------------------------------------------- #


def _relay_body(pr_ref: str, event: ReviewEvent, objections: str | None, head: str) -> str:
    outcome = _outcome(event, objections, head)
    return f"{render_relay_heading(pr_ref, head)}\n\nVERDICT: {event.value}\n\n{outcome.body}"


def test_counter_counts_only_this_prs_advisory_approvals_by_the_relay_author() -> None:
    msgs = [
        (RELAY_AUTHOR, _relay_body(_PR, ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa1")),  # counted
        (RELAY_AUTHOR, _relay_body(_PR, ReviewEvent.APPROVE, "[]", "aaaaaaa2")),  # clean
        (RELAY_AUTHOR, _relay_body(_PR, ReviewEvent.APPROVE, None, "aaaaaaa3")),  # missing
        (RELAY_AUTHOR, _relay_body(_PR, ReviewEvent.REQUEST_CHANGES, _BLOCKING, "aaaaaaa4")),
        (RELAY_AUTHOR, _relay_body("o/r#70", ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa5")),
        (RELAY_AUTHOR, _relay_body("o/other#7", ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa6")),
        ("Einstein", _relay_body(_PR, ReviewEvent.APPROVE, _ADVISORY, "aaaaaaa7")),  # quoted
    ]
    assert prior_advisory_approvals(msgs, _PR) == 1


def test_counter_reads_a_heading_without_a_head_sha() -> None:
    body = (
        f"{render_relay_heading(_PR, None)}\n\nVERDICT: APPROVE\n\n"
        f"{_outcome(ReviewEvent.APPROVE, _ADVISORY, 'aaaaaaa1').body}"
    )
    assert prior_advisory_approvals([(RELAY_AUTHOR, body)], _PR) == 1


def test_counter_is_zero_on_empty_history() -> None:
    assert prior_advisory_approvals([], _PR) == 0


# ---------------------------------------------------------------------------
# PR #365 PR-gate advisory (msg-4850), human-chosen B: the merge-request label is resolved
# against the gate's admitted set, not hardcoded beside it.
# ---------------------------------------------------------------------------


def test_merge_is_not_a_tier_c_label_and_no_relay_text_teaches_it() -> None:
    """msg-4361 (restated 2026-10-03): a merge is requested by the PR, not escalated."""
    assert "merge-protected" not in ADMIT_LABELS
    assert "merge-protected" not in MERGE_WAIT_LINE
    assert "merge-protected" not in ADVISORY_SELF_TRIAGE_INSTRUCTION
    assert "NEXT: pr-review" in ADVISORY_SELF_TRIAGE_INSTRUCTION
    assert not any(ln.startswith("TIER-C:") for ln in MERGE_WAIT_LINE.splitlines())


def test_require_admitted_fails_loudly_on_an_unadmitted_label() -> None:
    assert require_admitted("goal", where="t") == "goal"
    with pytest.raises(RuntimeError, match=r"gate_records: .*'merge-guarded'"):
        require_admitted("merge-guarded", where="gate_records")


# ---------------------------------------------------------------------------
# T-gate-relay-routes-develop-approvals-to-human (Bohr msg-7574 / msg-7582 v0.4.1, Einstein go):
# an APPROVE on an auto-merge base (develop) with green CI is merged by the loop (route MERGE),
# not parked at the human as a merge wait.
# ---------------------------------------------------------------------------

_HEAD = "abcdef1"


class _BaseDriver:
    """``fetch_pr_base_ref``. The router never uses it as its input (PR #693 gate round 1 Obj-1);
    the relay calls it only on the MERGE route, as a check that the reviewed base is still the
    PR's base (round 2 Obj-1). Tests that must not reach that check pass an exception."""

    def __init__(self, base: str | Exception) -> None:
        self._base = base
        self.base_reads: list[PrRef] = []

    async def fetch_pr_base_ref(self, pr: PrRef) -> str:
        self.base_reads.append(pr)
        if isinstance(self._base, Exception):
            raise self._base
        return self._base

    async def aclose(self) -> None:  # pragma: no cover - never reached
        return None


async def _relay_with(
    mcp: _ThreadMcp, outcome: PrReviewOutcome, driver: _BaseDriver, implementer: str | None = _IMPL
) -> dict[str, Any]:
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    return await orch._post_design_relay(
        project="p", design_thread=_DESIGN, pr_ref=_PR, outcome=outcome, implementer=implementer
    )


_E, _M, _OK = ObjectionParse.EMPTY, ObjectionParse.MISSING, ObjectionParse.OK
_S = CiState.SUCCESS
_APPROVE, _RC, _COMMENT = ReviewEvent.APPROVE, ReviewEvent.REQUEST_CHANGES, ReviewEvent.COMMENT


@pytest.mark.parametrize(
    ("verdict", "objections", "prior", "base", "ci", "expected"),
    [
        # row 1: REQUEST_CHANGES -> implementer, whatever the base
        (_RC, _OK, 0, "develop", _S, RelayRoute.IMPLEMENTER),
        (_RC, _OK, 0, "main", _S, RelayRoute.IMPLEMENTER),
        # row 2: clean APPROVE on an auto base with green CI -> merge
        (_APPROVE, _E, 0, "develop", _S, RelayRoute.MERGE),
        (_APPROVE, _M, 0, "develop", _S, RelayRoute.MERGE),
        # row 3: clean APPROVE anywhere else -> human (merge wait)
        (_APPROVE, _E, 0, "main", _S, RelayRoute.HUMAN),
        (_APPROVE, _E, 0, "release/1.2", _S, RelayRoute.HUMAN),
        (_APPROVE, _E, 0, "feature/x", _S, RelayRoute.HUMAN),
        (_APPROVE, _E, 0, None, _S, RelayRoute.HUMAN),
        (_APPROVE, _E, 0, "Develop", _S, RelayRoute.HUMAN),  # exact match only
        (_APPROVE, _E, 0, "develop", CiState.PENDING, RelayRoute.HUMAN),
        (_APPROVE, _E, 0, "develop", CiState.FAILURE, RelayRoute.HUMAN),
        (_APPROVE, _E, 0, "develop", CiState.UNKNOWN, RelayRoute.HUMAN),
        (_APPROVE, _E, 0, "develop", None, RelayRoute.HUMAN),
        # row 4: first advisory APPROVE -> implementer triage, whatever the base
        (_APPROVE, _OK, 0, "develop", _S, RelayRoute.IMPLEMENTER),
        (_APPROVE, _OK, 0, "main", _S, RelayRoute.IMPLEMENTER),
        # row 5: later advisory APPROVE on an auto base with green CI -> merge
        (_APPROVE, _OK, 1, "develop", _S, RelayRoute.MERGE),
        # row 4b: advisory APPROVE with an unread history -> human, even on an auto base
        # (PR #503 gate round 2, Fermi msg-7618: never merge untriaged advisories)
        (_APPROVE, _OK, None, "develop", _S, RelayRoute.HUMAN),
        (_APPROVE, _OK, None, "main", _S, RelayRoute.HUMAN),
        (_APPROVE, _OK, None, None, _S, RelayRoute.HUMAN),
        # row 6: later advisory APPROVE anywhere else -> human
        (_APPROVE, _OK, 1, "main", _S, RelayRoute.HUMAN),
        (_APPROVE, _OK, 2, "develop", CiState.PENDING, RelayRoute.HUMAN),
        # row 7: COMMENT -> human, even on develop
        (_COMMENT, _E, 0, "develop", _S, RelayRoute.HUMAN),
        (_COMMENT, _OK, 0, "develop", _S, RelayRoute.HUMAN),
    ],
)
def test_d1_seven_row_table_with_base_and_ci(
    verdict: ReviewEvent,
    objections: ObjectionParse,
    prior: int | None,
    base: str | None,
    ci: CiState | None,
    expected: RelayRoute,
) -> None:
    assert decide_relay_route(verdict, objections, prior, _IMPL, base, ci) is expected


def test_d1_no_implementer_never_merges() -> None:
    for impl in (None, ""):
        assert decide_relay_route(_APPROVE, _E, 0, impl, "develop", _S) is RelayRoute.HUMAN


def test_d1_allow_list_matches_the_instruction_target() -> None:
    """The allow-list and MERGE_SELF_INSTRUCTION's git target must agree (PR #503 gate).

    The instruction hardcodes ``develop``; a route decided for any other base would tell the
    implementer to merge into the wrong branch. Extending AUTO_MERGE_BASES must fail here until
    the instruction is rendered per base.
    """
    assert frozenset({"develop"}) == AUTO_MERGE_BASES
    (only_base,) = AUTO_MERGE_BASES
    assert f"HEAD:refs/heads/{only_base}" in MERGE_SELF_INSTRUCTION
    assert f"--detach origin/{only_base}" in MERGE_SELF_INSTRUCTION
    assert "auto_merge_bases" not in inspect.signature(decide_relay_route).parameters
    assert decide_relay_route(_APPROVE, _E, 0, _IMPL, "staging", _S) is RelayRoute.HUMAN


def test_d1_advisory_approve_with_unread_history_goes_to_human() -> None:
    """An unread history must not let advisories skip triage into a merge (Fermi msg-7618 #3)."""
    assert decide_relay_route(_APPROVE, _OK, None, _IMPL, "develop", _S) is RelayRoute.HUMAN


def test_d1_clean_approve_with_unread_history_still_merges_on_develop() -> None:
    """No advisories, nothing to triage: an unread history does not change the clean row."""
    for objections in (_E, _M):
        got = decide_relay_route(_APPROVE, objections, None, _IMPL, "develop", _S)
        assert got is RelayRoute.MERGE


def test_d1_advisory_approve_with_unread_history_on_main_goes_to_human() -> None:
    """The main-bound case stays the human merge wait, as before this PR."""
    assert decide_relay_route(_APPROVE, _OK, None, _IMPL, "main", _S) is RelayRoute.HUMAN


@pytest.mark.anyio
async def test_d3_develop_approve_relay_wakes_the_implementer_to_merge() -> None:
    driver = _BaseDriver("develop")
    outcome = _outcome(_APPROVE, "[]", _HEAD, base_ref="develop")
    relay = await _relay_with(_ThreadMcp(), outcome, driver)
    body: str = relay["content"]
    assert relay["route"] is RelayRoute.MERGE
    # The content path carried the base (D2); the one read is PR #693 gate round 2 Obj-1's check
    # that the reviewed base is still the PR's base, never the route's input.
    assert len(driver.base_reads) == 1
    assert body.endswith(
        f"{render_merge_self_line(_PR, _HEAD)}\n\n{MERGE_SELF_INSTRUCTION}\n\nNEXT: {_IMPL}"
    )
    assert parse_next_token(body) == _IMPL
    assert is_merge_self_relay(body)
    assert not is_merge_wait_relay(body)
    assert MERGE_WAIT_LINE not in body
    assert not any(ln.startswith("TIER-C:") for ln in body.splitlines())
    assert ADVISORY_SELF_TRIAGE_INSTRUCTION not in body
    # Exactly one column-zero MERGE-SELF line, and it names the PR and the reviewed head.
    marks = [ln for ln in body.splitlines() if ln.startswith(MERGE_SELF_MARK)]
    assert marks == [render_merge_self_line(_PR, _HEAD)]
    assert f"pr={_PR}" in marks[0]
    assert f"head={_HEAD}" in marks[0]


@pytest.mark.anyio
@pytest.mark.parametrize("base", ["main", "release/2.0", None])
async def test_d3_non_auto_base_keeps_the_merge_wait(base: str | None) -> None:
    driver = _BaseDriver(base if base is not None else MagickitMcpError("down"))
    outcome = _outcome(_APPROVE, "[]", _HEAD, base_ref=base)
    relay = await _relay_with(_ThreadMcp(), outcome, driver)
    assert relay["route"] is RelayRoute.HUMAN
    assert relay["content"].endswith(f"{MERGE_WAIT_LINE}\nNEXT: human")
    assert not is_merge_self_relay(relay["content"])
    assert MERGE_SELF_INSTRUCTION not in relay["content"]


@pytest.mark.anyio
@pytest.mark.parametrize("ci", [CiState.PENDING, CiState.FAILURE, CiState.UNKNOWN])
async def test_d3_develop_without_green_ci_keeps_the_merge_wait(ci: CiState) -> None:
    driver = _BaseDriver(AssertionError("must not be read"))
    outcome = _outcome(_APPROVE, "[]", _HEAD, base_ref="develop", ci=ci)
    relay = await _relay_with(_ThreadMcp(), outcome, driver)
    assert relay["route"] is RelayRoute.HUMAN
    assert is_merge_wait_relay(relay["content"])
    assert driver.base_reads == []


@pytest.mark.anyio
async def test_d3_advisory_chain_on_develop_triages_once_then_merges() -> None:
    mcp = _ThreadMcp()
    driver = _BaseDriver("develop")  # read only to confirm the reviewed base on the MERGE route
    first_outcome = _outcome(_APPROVE, _ADVISORY, "aaaaaaa1", base_ref="develop")
    first = await _relay_with(mcp, first_outcome, driver)
    assert first["route"] is RelayRoute.IMPLEMENTER
    assert ADVISORY_SELF_TRIAGE_INSTRUCTION in first["content"]
    second_outcome = _outcome(_APPROVE, _ADVISORY, "bbbbbbb2", base_ref="develop")
    second = await _relay_with(mcp, second_outcome, driver)
    assert second["route"] is RelayRoute.MERGE
    assert MERGE_SELF_INSTRUCTION in second["content"]
    # The MERGE relay is still counted as an advisory APPROVE: the instruction does not change
    # how prior_advisory_approvals parses the body.
    pairs = [(m["author"], m["content"]) for m in mcp.messages]
    assert prior_advisory_approvals(pairs, _PR) == 2


# ---- D2: the replay paths carry no reviewed base, so they never merge ----------------------- #
#
# PR #693 gate round 1 Obj-1 (T-enforce-develop-branch-flow-all-repos S2): before, the relay read
# the base once here for an APPROVE whose review captured none, and could route MERGE on it. That
# read can see a base the PR was retargeted to after the review, so it authorized merging a diff
# no review examined against that base. Only the reviewed base may authorize MERGE now.


@pytest.mark.anyio
@pytest.mark.parametrize(
    "now_base",
    ["develop", "main", MagickitMcpError("x"), RuntimeError("github down"), KeyError("base")],
)
async def test_d2_replay_approve_never_reads_the_base_and_waits(
    now_base: str | Exception,
) -> None:
    driver = _BaseDriver(now_base)
    outcome = _outcome(_APPROVE, "[]", _HEAD, base_ref=None)
    relay = await _relay_with(_ThreadMcp(), outcome, driver)
    assert relay["route"] is RelayRoute.HUMAN
    assert is_merge_wait_relay(relay["content"])
    assert not is_merge_self_relay(relay["content"])
    assert driver.base_reads == []


@pytest.mark.anyio
async def test_d2_base_is_not_read_when_it_cannot_change_the_answer() -> None:
    pending = CiState.PENDING
    cases: list[tuple[PrReviewOutcome, str | None]] = [
        (_outcome(_RC, _BLOCKING, _HEAD, base_ref=None), _IMPL),  # RC: implementer anyway
        (_outcome(_COMMENT, "[]", _HEAD, base_ref=None), _IMPL),  # COMMENT: human anyway
        (_outcome(_APPROVE, _ADVISORY, _HEAD, base_ref=None), _IMPL),  # first advisory: triage
        (_outcome(_APPROVE, "[]", _HEAD, base_ref=None), None),  # no implementer
        (_outcome(_APPROVE, "[]", None, base_ref=None), _IMPL),  # no reviewed head to bind
        (_outcome(_APPROVE, "[]", _HEAD, base_ref=None, ci=pending), _IMPL),  # CI not green
    ]
    for outcome, impl in cases:
        driver = _BaseDriver(AssertionError("must not be read"))
        relay = await _relay_with(_ThreadMcp(), outcome, driver, implementer=impl)
        # Nothing reads it here: the route cannot change, and the verdict-base marker names only
        # a base the review itself captured (none here), never one read at relay time.
        assert driver.base_reads == [], outcome
        assert verdict_base(relay["content"]) is None
        assert relay["route"] is not RelayRoute.MERGE


@pytest.mark.anyio
async def test_d2_no_reviewed_head_never_merges_even_on_develop() -> None:
    driver = _BaseDriver(AssertionError("must not be read"))
    outcome = _outcome(_APPROVE, "[]", None, base_ref="develop")
    relay = await _relay_with(_ThreadMcp(), outcome, driver)
    assert relay["route"] is RelayRoute.HUMAN


# ---- the instruction does not change what any relay reader parses --------------------------- #


def test_merge_self_instruction_is_inert_to_every_relay_reader() -> None:
    instr = MERGE_SELF_INSTRUCTION
    assert parse_next_token(instr) is None
    assert not is_merge_wait_relay(instr)
    assert not is_merge_self_relay(instr)
    assert parse_verdict_footer(instr) is None
    assert parse_objections(instr).status is ObjectionParse.MISSING
    assert not any(ln.startswith("TIER-C:") for ln in instr.splitlines())
    # v0.8 quotes the human hand-off lines inline; none may stand at column zero, where the
    # conductor would read it as this relay's own HUMAN-TASK / TIER-C-CHECK / NEXT line.
    for prefix in ("HUMAN-TASK:", "TIER-C-CHECK:", "NEXT:", "STOP:", "BLOCKED-ON:", "ASK:"):
        assert not any(ln.lstrip().startswith(prefix) for ln in instr.splitlines()), prefix
    assert _SENTINEL not in instr
    # The same holds for the reworded advisory instruction (D3).
    assert parse_next_token(ADVISORY_SELF_TRIAGE_INSTRUCTION) is None
    assert not is_merge_self_relay(ADVISORY_SELF_TRIAGE_INSTRUCTION)


@pytest.mark.anyio
@pytest.mark.parametrize("objections", [_ADVISORY, "[]", None])
async def test_merge_relay_parses_as_its_critique(objections: str | None) -> None:
    mcp = _ThreadMcp()
    driver = _BaseDriver("develop")
    if objections == _ADVISORY:  # spend the triage turn so the advisory APPROVE reaches MERGE
        await _relay_with(
            mcp, _outcome(_APPROVE, _ADVISORY, "aaaaaaa1", base_ref="develop"), driver
        )
    outcome = _outcome(_APPROVE, objections, _HEAD, base_ref="develop")
    relay = await _relay_with(mcp, outcome, driver)
    assert relay["route"] is RelayRoute.MERGE
    body: str = relay["content"]
    assert parse_objections(body).status is parse_objections(outcome.body).status
    assert parse_verdict_footer(body) == parse_verdict_footer(outcome.body)
    tail = read_relay_tail(RELAY_AUTHOR, body)
    assert tail is not None
    assert tail.pr_ref == _PR
    assert tail.token == _IMPL
    assert tail.hold_head is None
    assert tail.merge_self is True


def test_merge_self_instruction_snapshot() -> None:
    """D3 v0.5.1 wording (msg-7580 steps, msg-7582 Observation 1, msg-7591 detached-HEAD merge,
    msg-7592 advisory 1 merge message) with the failure branch replaced by
    T-enforce-develop-branch-flow-all-repos v0.8 (msg-11672 table B, msg-11666 / 11668 / 11670
    hand-offs). The branch is taken by the implementer's model, so the text is the contract:
    change it on purpose, here."""
    instr = MERGE_SELF_INSTRUCTION
    for needle in (
        # steps
        "1. `gh pr view <n> --repo <owner/repo> --json state,headRefOid,baseRefName,mergeCommit`",
        "`gh pr view` が失敗した、または結果を読めなかった場合は merge を実行せず、"
        "手順 4 の「結果不明」",
        "2. 1〜3 行目のどれにも当たらない",
        "a. `git status --porcelain` に何か出たら、何も始めずに手順 3 に進む",
        'b. `git fetch origin "+refs/heads/develop:refs/remotes/origin/develop" '
        '"refs/pull/<n>/head"`',
        "`git cat-file -e <レビューした sha>` で sha が取れたかを確かめる",
        "取れていなければ手順 3 に進む",
        "c. `git switch --detach origin/develop`",
        'd. `git merge --no-ff <レビューした sha> -m "Merge PR #<n> into develop"`',
        "e. `git push origin HEAD:refs/heads/develop` (force は付けない)",
        "`git merge --abort`",
        "手元の develop ブランチには触らない",
        # v0.6-v0.8: query before concluding anything about the push
        "push の失敗は remote が更新されなかったことを意味しない",
        'a. `git fetch origin "+refs/heads/develop:refs/remotes/origin/develop"`',
        "c. `git cat-file -e <レビューした sha>^{commit}`",
        "d. `git merge-base --is-ancestor <レビューした sha> origin/develop` の終了コード",
        "(0 = 含む、1 = 含まない、それ以外 = 判定できない)",
        "結果を表 B で上から順に評価し、最初に当たった行で分類を決める",
        # table B (msg-11672), verbatim order
        "| 2 | 手順 3 a の fetch が失敗した | 結果不明 |",
        "| 3 | `gh pr view` が失敗した、または PR の state を読めない | 結果不明 |",
        "| 4 | cat-file が失敗した (head のオブジェクトが無い) | 結果不明 |",
        "| 5 | 祖先判定の終了コードが 0 でも 1 でもない | 結果不明 |",
        "| 6 | 祖先判定が 0、かつ PR が MERGED | 更新済み |",
        "| 7 | 祖先判定が 1、かつ PR が OPEN | 照会時点で未包含 |",
        "| 8 | 上のどれにも当たらない組み合わせ",
        # per-class handling
        "- 更新済み: push は失敗に終わったが develop には入っていた",
        "人への作業は出さない",
        "失敗が push の non-fast-forward による拒否で、まだ再試行していなければ",
        "1 回だけやり直す (再試行はこの場合の 1 回だけ)",
        "PR は OPEN」と書き (push が届かなかったとは書かない)",
        "「push の結果は不明」と書き、push したかどうかは断定しない",
        "`TIER-C-CHECK: none`、`NEXT: human` の 3 行にする",
        "値や秘密は書かない",
        # table A
        "| 1. merge 済み | 既存の merge commit を報告し、proposer に `NEXT:` で渡す |",
        "| 2. merge されずに close 済み |",
        "このスレッドの作業はこの PR では landing していない",
        "| 3. open で、head がレビューした sha と違う、または baseRefName が develop でない",
        "報告し、`NEXT: pr-review <PR>` で gate に戻す |",
        "| 4. merge に成功 | merge commit を報告し、proposer に `NEXT:` で渡す |",
        # never Tier C, never gh pr merge
        "`TIER-C:` 行は書かないこと (develop への merge は Tier A)",
        "`gh pr merge` は使わない",
    ):
        assert needle in instr, needle
    # The pre-v0.8 rule this replaced must be gone: it sent every failure to the proposer.
    assert "merge の再試行はしない" not in instr
    assert "どの行でも `TIER-C:` 行や `NEXT: human` は書かないこと" not in instr
    digest = hashlib.sha256(instr.encode("utf-8")).hexdigest()
    assert digest == "f2fb3c0b894eb383c5b00f881b09bf1cb4ed64560b1a18119e9e5f1486f4ee41"


def _table_b_rows(instr: str) -> list[tuple[int, str, str]]:
    rows: list[tuple[int, str, str]] = []
    after = instr.split("表 B", 1)[1]
    for line in after.splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) == 3 and cells[0].isdigit():
            rows.append((int(cells[0]), cells[1], cells[2]))
    return rows


def test_merge_self_recovery_moved_pr_precedes_every_unknown_row() -> None:
    """PR #693 gate round 3 Obj-1: a PR the recovery query saw OPEN with another head or another
    base is classified 対象変更 (back to the gate) BEFORE any 結果不明 row, so a failed fetch,
    cat-file or ancestry check never turns a retargeted PR into a manual develop merge."""
    instr = MERGE_SELF_INSTRUCTION
    rows = _table_b_rows(instr)
    assert [n for n, _c, _k in rows] == list(range(1, 9))
    first_n, first_cond, first_class = rows[0]
    assert first_class == "対象変更"
    for needle in (
        "`gh pr view` が成功し",
        "OPEN",
        "headRefOid がレビューした sha と違う",
        "baseRefName が develop でない",
        "fetch や祖先判定の成否によらない",
    ):
        assert needle in first_cond, needle
    # every row that can end in a manual merge comes after it
    for n, _cond, klass in rows[1:]:
        assert klass != "対象変更"
        if klass in ("結果不明", "照会時点で未包含"):
            assert n > first_n
    # and the class's handling is "gate, no human task"
    handling = instr.split("   - 対象変更:", 1)[1].split("\n   - ", 1)[0]
    assert "表 A の 3 行目に従う" in handling
    assert "人への作業も出さず" in handling
    assert "HUMAN-TASK" not in handling
    row3 = "| 3. open で、head がレビューした sha と違う、または baseRefName が develop でない"
    assert row3 in instr and "`NEXT: pr-review <PR>` で gate に戻す" in instr


def test_merge_self_manual_merge_requires_pr_identity_check() -> None:
    """PR #693 gate round 3 Obj-1: both manual-merge hand-offs (照会時点で未包含 and 結果不明)
    make the human confirm OPEN, the reviewed head and the develop base before merging, and say
    to send a changed PR back to the gate instead of merging it."""
    instr = MERGE_SELF_INSTRUCTION
    tasks = [part.split("`", 1)[0] for part in instr.split("`HUMAN-TASK: ")[1:]]
    assert len(tasks) == 2
    for task in tasks:
        assert "PR が OPEN で head が" in task, task
        assert "base が develop のまま" in task, task
        assert "merge せずこのスレッドで gate に戻す" in task, task
    unknown = tasks[1]
    assert "ときに限り develop へ手で merge する" in unknown
    # PR #693 gate round 4 Obj-4-1: 結果不明 is also reached by table B row 8, where every
    # inquiry succeeded, so the task must not claim the inquiry failed.
    assert "照会結果から push の成否を確定できなかった" in unknown
    assert "状態の照会もできなかった" not in instr


# ---- msg-7591 "実装時の要件": every command the instruction tells the implementer to run ------ #
#
# What "the real permission check" is, measured rather than assumed: the loop's implementer has NO
# per-call classifier. ``ImplementerSdkAdapter`` runs ``bypassPermissions`` with
# ``can_use_tool=None`` (removed 2026-08-20; pinned by test_spawn_routes_inference_via_base_url in
# tests/test_implementer_adapter.py), so no in-process check can refuse a refspec push to develop.
# What remains is (a) the server-side ``guard-default-branch`` ruleset, which covers only the
# default branch (main), and (b) the Tier A / Tier C policy the implementer is TOLD in its system
# prompt and in OBL-MERGE-MECHANISM — the one the model holds itself to, and the one that halts a
# session when a harness enforces it. The tests below hold every command to (b), so a future
# edit cannot slip a forbidden verb into the text the model is asked to execute.

_CMD_RE = re.compile(r"`((?:git|gh) [^`]*)`")

#: The commands the MERGE route may run, in instruction order. Adding one is a deliberate change.
_EXPECTED_COMMANDS = [
    "gh pr merge",  # named only to forbid it ("`gh pr merge` は使わない")
    "git merge",  # prose: "merge は detached HEAD 上の `git merge` と `git push` で行い"
    "git push",
    "gh pr view <n> --repo <owner/repo> --json state,headRefOid,baseRefName,mergeCommit",
    "gh pr view",
    "git status --porcelain",
    'git fetch origin "+refs/heads/develop:refs/remotes/origin/develop" "refs/pull/<n>/head"',
    "git cat-file -e <レビューした sha>",
    "git switch --detach origin/develop",
    'git merge --no-ff <レビューした sha> -m "Merge PR #<n> into develop"',
    "git push origin HEAD:refs/heads/develop",
    "git rev-parse -q --verify MERGE_HEAD",
    "git merge --abort",
    "git switch",
    # v0.8 step 3: the read-only query (msg-11672). The develop fetch names its tracking
    # destination so a single-branch clone refreshes origin/develop (PR #693 gate round 2 Obj-2).
    'git fetch origin "+refs/heads/develop:refs/remotes/origin/develop"',
    "gh pr view",
    "git cat-file -e <レビューした sha>^{commit}",
    "git merge-base --is-ancestor <レビューした sha> origin/develop",
    "gh pr view",  # table B row 1 (PR #693 gate round 3 Obj-1): a moved PR, read by step 3 b
    "gh pr view",  # table B row 3: the same read failed
]

#: Tier C as the implementer system prompt states it (merge/push to main, force-push, history
#: rewrite, deleting) plus OBL-MERGE-MECHANISM's ``gh pr merge``.
_FORBIDDEN = [
    re.compile(r"\breset\b"),
    re.compile(r"\brebase\b"),
    re.compile(r"\bfilter-branch\b"),
    re.compile(r"--force\b|--force-with-lease\b|(?:^|\s)-f\b"),
    re.compile(r"\bpush\b.*\s\+\S"),  # +refspec is a force push
    re.compile(r"\bmain\b|\bmaster\b"),
    re.compile(r"--delete\b|(?:^|\s)-[dD]\b|\bbranch\b|\brm\b|\bclean\b|\bstash\b"),
    re.compile(r"\bcheckout\b"),
]


def _instructed_commands() -> list[str]:
    return _CMD_RE.findall(MERGE_SELF_INSTRUCTION)


def test_merge_self_command_inventory_is_exactly_the_reviewed_set() -> None:
    assert _instructed_commands() == _EXPECTED_COMMANDS


def test_merge_self_commands_stay_inside_the_implementer_allow_list() -> None:
    for cmd in _instructed_commands():
        for pattern in _FORBIDDEN:
            assert not pattern.search(cmd), (cmd, pattern.pattern)
    # gh pr merge appears only as the thing NOT to use.
    assert "`gh pr merge` は使わない" in MERGE_SELF_INSTRUCTION
    assert _instructed_commands().count("gh pr merge") == 1


def test_merge_self_pushes_only_develop_and_never_forces() -> None:
    pushes = [c for c in _instructed_commands() if c.startswith("git push ")]
    assert pushes == ["git push origin HEAD:refs/heads/develop"]
    for push in pushes:
        dest = push.split()[-1].split(":")[-1]
        assert dest == "refs/heads/develop"
        assert not push.split()[-1].startswith("+")


def test_merge_self_never_moves_a_local_branch() -> None:
    # msg-7591: the merge runs on a detached HEAD so a rejected push leaves no local branch
    # holding an unpushed merge commit (Einstein msg-7590), with no reset needed to undo it.
    switches = [c for c in _instructed_commands() if c.startswith("git switch")]
    assert switches == ["git switch --detach origin/develop", "git switch"]
    assert "git switch develop" not in MERGE_SELF_INSTRUCTION
    assert "-c develop" not in MERGE_SELF_INSTRUCTION
    assert "--ff-only" not in MERGE_SELF_INSTRUCTION
    for forbidden in ("reset --hard", "--force", "gh pr merge <"):
        assert forbidden not in MERGE_SELF_INSTRUCTION
