"""R6 advisory promotion (T-gate-advisory-approve-pr-review-rejected-by-r6 v0.2).

An advisory-only APPROVE is relayed to the implementer for triage
(:data:`~spirrow_mindwire.conductor.gate_records.ADVISORY_SELF_TRIAGE_INSTRUCTION`), which tells
it to hand the PR back with ``NEXT: pr-review``. On an unchanged head that hand-off is R6
(ALREADY_REVIEWED). Before this change R6 stopped at the human (msg-11074, verimend msg-591).
Now the conductor carries the APPROVE on to MERGE or to the merge wait without re-firing the gate,
when, and only when, the implementer that relay named handed it back after the relay.

Test numbers follow the design (Bohr msg-11438 / msg-11440 v0.2).
"""

from __future__ import annotations

import json
import logging
from typing import Any

import pytest
from test_conductor_core import (
    _GREEN,
    _HEAD,
    _ROSTER,
    _conductor,
    _FakeChatroomMcp,
    _NoMsgIdForAuthorsMcp,
    _rollup,
    _ScriptedDispatcher,
    _ScriptedPrGate,
    _ScriptedRollupSource,
)

from spirrow_mindwire.conductor.core import Conductor, StopReason
from spirrow_mindwire.conductor.gate_records import (
    ADVISORY_PROMOTED_MERGE,
    ADVISORY_PROMOTED_MERGE_WAIT,
    ADVISORY_SELF_TRIAGE_INSTRUCTION,
    MERGE_SELF_MARK,
    MERGE_WAIT_LINE,
    MERGE_WAIT_MARK,
    RECEIVING_TERMINAL,
    RELAY_AUTHOR,
    RelayRoute,
    advisory_promoted_route,
    advisory_promotion_route,
    awaits_advisory_triage,
    ci_route_heads,
    prior_advisory_approvals,
    render_advisory_promoted_marker,
    render_merge_self_line,
    render_relay_heading,
    render_verdict_base_marker,
    verdict_heads,
)
from spirrow_mindwire.conductor.human_stop import HumanStop, classify_human_stop
from spirrow_mindwire.gate_admission import AdmissionResult, GateAdmission
from spirrow_mindwire.github.client import CiState, ReviewEvent
from spirrow_mindwire.naysayer.principles import objection_classes
from spirrow_mindwire.value_objects import Role, ThreadRef

_PR = "acme/widgets#7"
_SENTINEL = "<!-- mindwire:objections v1 -->"


def _advisory_class() -> str:
    return next(name for name, entry in objection_classes().items() if not entry.blocks)


_ADVISORY = json.dumps(
    [{"class": _advisory_class(), "where": "src/y.py:7", "evidence": "reads oddly"}]
)


def _critique(event: ReviewEvent, objections: str | None, head: str = _HEAD) -> str:
    parts = ["critique prose"]
    if objections is not None:
        parts.append(f"{_SENTINEL}\n{objections}")
    parts.append(f"VERDICT: {event.value}")
    parts.append(f"<!-- mindwire:verdict head_sha={head} event={event.value} -->")
    return "\n\n".join(parts)


#: The base the seeded verdicts were given against, as production's relay names it (R6 is keyed
#: by (head, base): T-enforce-develop-branch-flow-all-repos). A test whose PR sits on another
#: base reseeds with it via :func:`_seed_triaged`'s ``base``.
_SEED_BASE = "develop"


def _relay(
    event: ReviewEvent,
    objections: str | None,
    tail: str,
    head: str = _HEAD,
    base: str = _SEED_BASE,
) -> str:
    return (
        f"{render_relay_heading(_PR, head)}\n\n"
        f"VERDICT: {event.value} (ci=success)\n\n"
        f"{render_verdict_base_marker(base)}\n\n"
        f"{_critique(event, objections, head)}\n\n{tail}"
    )


def _advisory_relay(
    implementer: str = "Heisenberg", head: str = _HEAD, base: str = _SEED_BASE
) -> str:
    """The IMPLEMENTER-route relay of a first advisory APPROVE, as production writes it."""
    return _relay(
        ReviewEvent.APPROVE,
        _ADVISORY,
        f"{ADVISORY_SELF_TRIAGE_INSTRUCTION}\nNEXT: {implementer}",
        head,
        base,
    )


_TRIAGED = f"DECIDED: advisory 1 — not worth it\n\nNEXT: pr-review {_PR}"


class _BaseReadingGate(_ScriptedPrGate):
    """The fake gate plus the orchestrator's ``read_base_ref``; counts both."""

    def __init__(self, mcp: _FakeChatroomMcp, base: str | Exception | None) -> None:
        super().__init__(mcp, ReviewEvent.APPROVE)
        self._base = base
        self.base_reads: list[str] = []

    async def read_base_ref(self, pr_ref: str) -> str | None:
        self.base_reads.append(pr_ref)
        if isinstance(self._base, Exception):
            raise self._base
        return self._base


def _seed_triaged(
    mcp: _FakeChatroomMcp, *, nominator: str = "Heisenberg", base: str = _SEED_BASE
) -> None:
    mcp.seed(author="Heisenberg", content=f"opened\n\nNEXT: pr-review {_PR}")
    mcp.seed(author=RELAY_AUTHOR, content=_advisory_relay(base=base))
    mcp.seed(author=nominator, content=_TRIAGED)


async def _run(
    mcp: _FakeChatroomMcp, gate: _ScriptedPrGate, disp: _ScriptedDispatcher | None = None
) -> tuple[Any, _ScriptedDispatcher]:
    disp = disp or _ScriptedDispatcher(mcp, {})
    source = _ScriptedRollupSource(_rollup(*_GREEN))
    outcome = await _conductor(mcp, disp, orchestrator=gate, rollup_source=source).run()
    return outcome, disp


# ---- 1-3: the promotion ----------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_1_develop_base_promotes_to_merge_and_dispatches_the_implementer() -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp)
    gate = _BaseReadingGate(mcp, "develop")
    outcome, disp = await _run(mcp, gate)
    assert gate.fired == []  # the model is not called again
    assert gate.base_reads == [_PR]
    note = mcp.posts[0]
    assert note["author"] == RELAY_AUTHOR
    body = note["content"]
    assert render_merge_self_line(_PR, _HEAD) in body
    assert body.splitlines().count("NEXT: Heisenberg") == 1
    assert MERGE_WAIT_MARK not in body
    assert advisory_promoted_route(body, _HEAD) == ADVISORY_PROMOTED_MERGE
    # D2: the note names the relay it promotes and the hand-back that triaged it.
    assert "(m2)" in body and "handed it back in m3" in body
    # Dispatched on the note, as a MERGE-route relay dispatches on the relay.
    assert [role for role, _ in disp.dispatches] == [Role.IMPLEMENTER]
    assert disp.events[0].payload.body == body
    assert outcome.stop_reason is StopReason.NO_PROGRESS  # scripted implementer stays silent


@pytest.mark.anyio
async def test_2_main_base_promotes_to_the_merge_wait() -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, base="main")
    gate = _BaseReadingGate(mcp, "main")
    outcome, disp = await _run(mcp, gate)
    assert gate.fired == []
    assert disp.dispatches == []
    body = mcp.posts[-1]["content"]
    assert f"{MERGE_WAIT_LINE}\nNEXT: human" in body
    assert MERGE_SELF_MARK not in body
    assert advisory_promoted_route(body, _HEAD) == ADVISORY_PROMOTED_MERGE_WAIT
    assert outcome.stop_reason is StopReason.MERGE_WAIT


@pytest.mark.anyio
@pytest.mark.parametrize("base", [None, RuntimeError("github down")])
async def test_3_unread_base_promotes_to_the_merge_wait(base: Exception | None) -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp)
    gate = _BaseReadingGate(mcp, base)
    outcome, disp = await _run(mcp, gate)
    assert gate.fired == []
    assert disp.dispatches == []
    body = mcp.posts[-1]["content"]
    assert f"{MERGE_WAIT_LINE}\nNEXT: human" in body
    assert MERGE_SELF_MARK not in body
    assert advisory_promoted_route(body, _HEAD) == ADVISORY_PROMOTED_MERGE_WAIT
    assert outcome.stop_reason is StopReason.MERGE_WAIT


@pytest.mark.anyio
async def test_3_orchestrator_without_a_base_reader_promotes_to_the_merge_wait() -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp)
    gate = _ScriptedPrGate(mcp, ReviewEvent.APPROVE)  # no read_base_ref at all
    outcome, _ = await _run(mcp, gate)
    assert gate.fired == []
    assert advisory_promoted_route(mcp.posts[-1]["content"], _HEAD) == "merge_wait"
    assert outcome.stop_reason is StopReason.MERGE_WAIT


# ---- 4a / 4b: a second R6 on the same head --------------------------------------------------- #


@pytest.mark.anyio
async def test_4a_renomination_after_a_merge_promotion_goes_to_the_human_once() -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp)
    gate = _BaseReadingGate(mcp, "develop")
    await _run(mcp, gate)
    mcp.seed(author="Heisenberg", content=f"merge failed?\n\nNEXT: pr-review {_PR}")
    outcome, disp = await _run(mcp, gate)
    assert gate.fired == []
    assert disp.dispatches == []
    body = mcp.posts[-1]["content"]
    assert advisory_promoted_route(body, _HEAD) is None  # not promoted a second time
    assert MERGE_SELF_MARK not in body and MERGE_WAIT_MARK not in body
    assert body.rstrip().endswith("NEXT: human")
    assert outcome.stop_reason is StopReason.HUMAN


@pytest.mark.anyio
async def test_landed_already_reviewed_note_posts_no_extra_notice(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # msg-13235 round 2 (pr_gate_escalated): the already-reviewed note landed on the non-merge
    # route, so it explains the stop — no conductor notice is added and the note is the last msg.
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp)
    gate = _BaseReadingGate(mcp, "develop")
    await _run(mcp, gate)
    mcp.seed(author="Heisenberg", content=f"merge failed?\n\nNEXT: pr-review {_PR}")
    before = len(mcp.posts)
    with caplog.at_level(logging.INFO):
        outcome, _ = await _run(mcp, gate)
    assert outcome.stop_reason is StopReason.HUMAN
    (note,) = mcp.posts[before:]
    assert note["author"] == RELAY_AUTHOR
    assert outcome.last_msg_id == mcp._messages[-1]["msg_id"]
    (line,) = [r.getMessage() for r in caplog.records if "conductor stopped:" in r.getMessage()]
    assert "detail=pr_gate_escalated" in line.split()


@pytest.mark.anyio
async def test_4b_renomination_after_a_merge_wait_promotion_stays_a_merge_wait() -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, base="main")
    gate = _BaseReadingGate(mcp, "main")
    await _run(mcp, gate)
    mcp.seed(author="Heisenberg", content=f"still waiting\n\nNEXT: pr-review {_PR}")
    outcome, disp = await _run(mcp, gate)
    assert gate.fired == []
    assert disp.dispatches == []
    assert gate.base_reads == [_PR, _PR]  # one read per run (the R6 key), reused by the promotion
    body = mcp.posts[-1]["content"]
    assert advisory_promoted_route(body, _HEAD) is None
    assert f"{MERGE_WAIT_LINE}\nNEXT: human" in body
    assert outcome.stop_reason is StopReason.MERGE_WAIT


# ---- 5: other verdicts keep today's R6 --------------------------------------------------------- #


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("relay", "stop"),
    [
        # A clean APPROVE parked at the human is a merge-wait relay.
        (
            _relay(ReviewEvent.APPROVE, "[]", f"{MERGE_WAIT_LINE}\nNEXT: human"),
            StopReason.MERGE_WAIT,
        ),
        # An advisory APPROVE that was already the second one: a merge wait, not a triage.
        (
            _relay(ReviewEvent.APPROVE, _ADVISORY, f"{MERGE_WAIT_LINE}\nNEXT: human"),
            StopReason.MERGE_WAIT,
        ),
        # A MERGE-route relay re-nominated: human, as before.
        (
            _relay(
                ReviewEvent.APPROVE,
                _ADVISORY,
                f"{render_merge_self_line(_PR, _HEAD)}\n\nNEXT: Heisenberg",
            ),
            StopReason.HUMAN,
        ),
        (_relay(ReviewEvent.REQUEST_CHANGES, None, "NEXT: Heisenberg"), StopReason.HUMAN),
    ],
)
async def test_5_other_verdict_relays_keep_the_existing_r6(relay: str, stop: StopReason) -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author=RELAY_AUTHOR, content=relay)
    mcp.seed(author="Heisenberg", content=_TRIAGED)
    gate = _BaseReadingGate(mcp, "develop")
    outcome, disp = await _run(mcp, gate)
    assert gate.fired == []
    assert gate.base_reads == [_PR]  # the (head, base) R6 key reads it once; nothing else does
    assert disp.dispatches == []
    assert advisory_promoted_route(mcp.posts[-1]["content"], _HEAD) is None
    assert outcome.stop_reason is stop


# ---- 6: the promotion note is not counted ------------------------------------------------------ #


@pytest.mark.anyio
@pytest.mark.parametrize("base", ["develop", "main"])
async def test_6_the_promotion_note_is_not_a_verdict_nor_an_advisory_approve(base: str) -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, base=base)
    await _run(mcp, _BaseReadingGate(mcp, base))
    note = mcp.posts[0]["content"]
    assert advisory_promoted_route(note, _HEAD) is not None
    assert verdict_heads([note]) == frozenset()
    assert ci_route_heads([note]) == frozenset()
    assert prior_advisory_approvals([(RELAY_AUTHOR, note)], _PR) == 0
    assert (
        prior_advisory_approvals([(RELAY_AUTHOR, _advisory_relay()), (RELAY_AUTHOR, note)], _PR)
        == 1
    )


# ---- 7: who handed it back, and when (Einstein msg-11439 Obj-1-1) ------------------------------ #


@pytest.mark.anyio
async def test_7_a_nomination_by_another_role_is_not_promoted() -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, nominator="Bohr")
    gate = _BaseReadingGate(mcp, "develop")
    outcome, disp = await _run(mcp, gate)
    assert gate.fired == []
    assert gate.base_reads == [_PR]  # the (head, base) R6 key reads it once; nothing else does
    assert disp.dispatches == []
    assert advisory_promoted_route(mcp.posts[-1]["content"], _HEAD) is None
    assert outcome.stop_reason is StopReason.HUMAN


@pytest.mark.anyio
async def test_7_a_relay_that_named_someone_else_is_not_promoted() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author=RELAY_AUTHOR, content=_advisory_relay(implementer="Bohr"))
    mcp.seed(author="Heisenberg", content=_TRIAGED)
    gate = _BaseReadingGate(mcp, "develop")
    outcome, _ = await _run(mcp, gate)
    assert gate.base_reads == [_PR]  # the (head, base) R6 key reads it once; nothing else does
    assert advisory_promoted_route(mcp.posts[-1]["content"], _HEAD) is None
    assert outcome.stop_reason is StopReason.HUMAN


@pytest.mark.anyio
async def test_7_a_nomination_older_than_the_relay_is_not_promoted() -> None:
    # (f): the conductor's head is always the newest message, so this is driven on the method.
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Heisenberg", content=_TRIAGED)
    mcp.seed(author=RELAY_AUTHOR, content=_advisory_relay())
    gate = _BaseReadingGate(mcp, "develop")
    conductor = _conductor(mcp, _ScriptedDispatcher(mcp, {}), orchestrator=gate)
    messages = (await mcp.call_tool("chatroom_get_thread", {}))["messages"]
    decision = AdmissionResult(
        admission=GateAdmission.ALREADY_REVIEWED, rule="R6", reason="already reviewed"
    )
    note, route = await conductor._post_already_reviewed_note(
        _PR, decision, _rollup(*_GREEN), messages, messages[0]
    )
    assert route.value == "human"
    assert gate.base_reads == [_PR]  # the (head, base) R6 key reads it once; nothing else does
    assert advisory_promoted_route(note["content"], _HEAD) is None


# ---- 8: receiving threads keep their existing R6 (PR #675 gate round 1) ----------------------- #


_RECEIVING = "T-gate-request-widgets-7"


@pytest.mark.anyio
@pytest.mark.parametrize("base", ["develop", "main", None])
async def test_8_a_receiving_thread_is_never_promoted(base: str | None) -> None:
    """A review-request receiving thread settles on R6, whatever the base: no promotion note, no
    MERGE-SELF / MERGE-WAIT tail, no implementer dispatch, ``STOP: done`` and SETTLED."""
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, base=base or "develop")
    gate = _BaseReadingGate(mcp, base)
    disp = _ScriptedDispatcher(mcp, {})
    conductor = Conductor(
        mcp=mcp,
        dispatcher=disp,
        thread_ref=ThreadRef(
            project_id="spirrow-mindwire",
            thread_id=_RECEIVING,
            chatroom_uri=f"magickit://chatroom/thread/{_RECEIVING}",
        ),
        roster=_ROSTER,  # names Heisenberg as implementer: the receiving thread ignores it
        naysayer_identity="Einstein",
        orchestrator=gate,
        rollup_source=_ScriptedRollupSource(_rollup(*_GREEN)),
    )
    outcome = await conductor.run()
    assert gate.fired == []
    assert gate.base_reads == [_PR]  # the (head, base) R6 key reads it once; nothing else does
    assert disp.dispatches == []
    body = mcp.posts[-1]["content"]
    assert advisory_promoted_route(body, _HEAD) is None
    assert MERGE_SELF_MARK not in body and MERGE_WAIT_MARK not in body
    assert not [line for line in body.splitlines() if line.startswith("NEXT:")]
    assert body.rstrip().endswith(RECEIVING_TERMINAL)
    assert outcome.stop_reason is StopReason.SETTLED


# ---- pure helpers ------------------------------------------------------------------------------ #


def test_awaits_advisory_triage_reads_only_the_implementer_route() -> None:
    assert awaits_advisory_triage(_advisory_relay())
    assert not awaits_advisory_triage(
        _relay(ReviewEvent.APPROVE, _ADVISORY, f"{MERGE_WAIT_LINE}\nNEXT: human")
    )
    assert not awaits_advisory_triage(
        _relay(ReviewEvent.APPROVE, _ADVISORY, f"{render_merge_self_line(_PR, _HEAD)}\nNEXT: H")
    )
    assert not awaits_advisory_triage(_relay(ReviewEvent.APPROVE, "[]", "NEXT: Heisenberg"))
    assert not awaits_advisory_triage(_relay(ReviewEvent.APPROVE, None, "NEXT: Heisenberg"))
    assert not awaits_advisory_triage(_relay(ReviewEvent.REQUEST_CHANGES, None, "NEXT: H"))


def test_promoted_marker_round_trips_per_head() -> None:
    marker = render_advisory_promoted_marker(head=_HEAD.upper(), route=ADVISORY_PROMOTED_MERGE)
    assert advisory_promoted_route(f"x\n\n{marker}", _HEAD) == "merge"
    assert advisory_promoted_route(f"x\n\n{marker}", "0" * 40) is None
    with pytest.raises(ValueError):
        render_advisory_promoted_marker(head=_HEAD, route="human")


@pytest.mark.parametrize(
    ("base", "ci", "expected"),
    [
        ("develop", CiState.SUCCESS, RelayRoute.MERGE),
        ("main", CiState.SUCCESS, RelayRoute.HUMAN),
        (None, CiState.SUCCESS, RelayRoute.HUMAN),
        ("develop", None, RelayRoute.HUMAN),
        ("develop", CiState.PENDING, RelayRoute.HUMAN),
    ],
)
def test_promotion_route_is_the_second_advisory_approve_row(
    base: str | None, ci: CiState | None, expected: RelayRoute
) -> None:
    assert advisory_promotion_route(_advisory_relay(), "Heisenberg", base, ci) is expected
    assert advisory_promotion_route(_advisory_relay(), None, base, ci) is RelayRoute.HUMAN


# ---- R6 keyed by (head, base) (T-enforce-develop-branch-flow-all-repos S2) --------------------- #


@pytest.mark.anyio
async def test_r6_does_not_hold_a_head_whose_base_moved() -> None:
    # The verdict was given against main; the PR now targets develop, so the diff under review
    # can differ and the gate fires again instead of R6 reusing the main-bound verdict.
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, base="main")
    gate = _BaseReadingGate(mcp, "develop")
    await _run(mcp, gate)
    assert gate.fired == [_PR]


@pytest.mark.anyio
async def test_r6_does_not_hold_a_verdict_written_without_a_base() -> None:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Heisenberg", content=f"opened\n\nNEXT: pr-review {_PR}")
    legacy = _advisory_relay().replace(f"{render_verdict_base_marker(_SEED_BASE)}\n\n", "")
    mcp.seed(author=RELAY_AUTHOR, content=legacy)
    mcp.seed(author="Heisenberg", content=_TRIAGED)
    gate = _BaseReadingGate(mcp, "develop")
    await _run(mcp, gate)
    assert gate.fired == [_PR]


class _FlakyBaseGate(_BaseReadingGate):
    """The first base read fails; any later one would answer ``develop``."""

    async def read_base_ref(self, pr_ref: str) -> str | None:
        self.base_reads.append(pr_ref)
        if len(self.base_reads) == 1:
            raise RuntimeError("github down")
        return "develop"


@pytest.mark.anyio
async def test_unread_current_base_keeps_head_only_r6_but_never_reaches_merge_self() -> None:
    # Heisenberg's own decision, kept by Bohr msg-11966 / Einstein go: when admission cannot read
    # the PR's base now, R6 stays head-only (the gate is not fired again), and from there the
    # promotion cannot reach a merge: it takes the merge wait, writes no MERGE-SELF line and
    # dispatches no implementer, even though a later read would have answered develop.
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, base="develop")
    gate = _FlakyBaseGate(mcp, None)
    outcome, disp = await _run(mcp, gate)
    assert gate.fired == []  # head-only R6 held the reviewed head
    assert gate.base_reads == [
        _PR
    ]  # read once per run; the failed answer is what the promotion uses
    assert disp.dispatches == []
    body = mcp.posts[-1]["content"]
    assert MERGE_SELF_MARK not in body
    assert render_merge_self_line(_PR, _HEAD) not in body
    assert advisory_promoted_route(body, _HEAD) == ADVISORY_PROMOTED_MERGE_WAIT
    assert outcome.stop_reason is StopReason.MERGE_WAIT


# ---- the decision material's human stop (T-human-stop-classification-for-decision-material) -- #
# v0.3 D2: the notes these writers post are read by ``classify_human_stop``. A promotion note and
# a merge-wait R6 note are not a human stop; the plain R6 note to the human is.


@pytest.mark.anyio
@pytest.mark.parametrize("base", ["develop", "main"])
async def test_the_promotion_note_written_is_no_human_stop(base: str) -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, base=base)
    await _run(mcp, _BaseReadingGate(mcp, base))
    note = mcp.posts[0]
    assert note["author"] == RELAY_AUTHOR
    assert advisory_promoted_route(note["content"], _HEAD) is not None
    result = classify_human_stop(note["author"], note["content"])
    assert result.kind is None and result.pr_ref is None


@pytest.mark.anyio
async def test_the_merge_wait_r6_note_written_is_no_human_stop() -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp, base="main")
    gate = _BaseReadingGate(mcp, "main")
    await _run(mcp, gate)
    mcp.seed(author="Heisenberg", content=f"still waiting\n\nNEXT: pr-review {_PR}")
    await _run(mcp, gate)
    note = mcp.posts[-1]
    assert advisory_promoted_route(note["content"], _HEAD) is None
    assert MERGE_WAIT_LINE in note["content"]
    result = classify_human_stop(note["author"], note["content"])
    assert result.kind is None and result.pr_ref is None


@pytest.mark.anyio
async def test_the_r6_note_to_the_human_after_a_promotion_is_already_reviewed() -> None:
    mcp = _FakeChatroomMcp()
    _seed_triaged(mcp)
    gate = _BaseReadingGate(mcp, "develop")
    await _run(mcp, gate)
    mcp.seed(author="Heisenberg", content=f"merge failed?\n\nNEXT: pr-review {_PR}")
    await _run(mcp, gate)
    note = mcp.posts[-1]
    assert note["content"].rstrip().endswith("NEXT: human")
    result = classify_human_stop(note["author"], note["content"])
    assert result.kind is HumanStop.ALREADY_REVIEWED
    assert result.pr_ref == _PR


@pytest.mark.anyio
async def test_merge_note_that_did_not_land_posts_the_unrouted_notice() -> None:
    # msg-13237 Obj-18-2. The R6 MERGE route is chosen only when there is an implementer
    # (``_post_already_reviewed_note``: ``relay_route is RelayRoute.MERGE and implementer``), so
    # on that route the reachable pr_gate_unrouted stop is the note coming back without a msg_id.
    # The note's post still stands in the thread; ONE new conductor notice follows it, is the
    # stop's last msg, and says the note's posting could not be confirmed (no msg_id).
    mcp = _NoMsgIdForAuthorsMcp(RELAY_AUTHOR)
    _seed_triaged(mcp)
    gate = _BaseReadingGate(mcp, "develop")
    outcome, disp = await _run(mcp, gate)
    assert outcome.stop_reason is StopReason.HUMAN
    assert disp.dispatches == []
    note, notice = mcp.posts
    assert note["author"] == RELAY_AUTHOR
    assert render_merge_self_line(_PR, _HEAD) in note["content"]
    assert notice["author"] == "conductor-relay"
    assert (
        "既にレビュー済みの注記の msg_id を取得できず、投稿を確認できなかった" in notice["content"]
    )
    assert notice["content"].rstrip().splitlines()[-1] == "NEXT: human"
    assert outcome.last_msg_id == mcp._messages[-1]["msg_id"]
