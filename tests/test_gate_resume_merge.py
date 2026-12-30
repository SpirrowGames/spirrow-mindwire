"""Gate resume of a MERGE relay — guard (i) no longer stops a verified auto-merge hand-off.

Thread T-guard-i-blocks-post-merge-readonly-checks. Design: Bohr msg-11390 案 A, revised by
msg-11392 (Obj-1-3: ``ALREADY_MERGED``); Einstein's go names what must be verified:

1. the conditions match the ordinary VERIFIED path — a MERGE resume is VERIFIED exactly when the
   relay writer's ``decide_relay_route`` would answer MERGE on the same facts read back from
   GitHub (:func:`test_verified_iff_d4_routes_merge_on_the_same_facts`);
2. a gate review carrying advisories is refused (CONTRADICTED, guard (i) → human);
3. a merged PR: same head → ``ALREADY_MERGED``; other head → CONTRADICTED;
4. after the ``ALREADY_MERGED`` notice no implementer is started.

The reproduction is lexora msg-1315 → msg-1326: a MERGE relay (``pr-gate-relay``, ``MERGE-SELF:``,
``NEXT: Heisenberg``) left at the head went to guard (i) on the next run.
"""

from __future__ import annotations

import logging
from collections.abc import Mapping
from typing import Any

import httpx
import pytest
from test_conductor_core import (
    _ROSTER,
    _FakeChatroomMcp,
    _is_new_notice,
    _ScriptedDispatcher,
    _thread_ref,
)

from spirrow_mindwire.conductor.core import Conductor, StopReason
from spirrow_mindwire.conductor.gate_records import (
    AUTO_MERGE_BASES,
    MERGE_SELF_INSTRUCTION,
    RELAY_AUTHOR,
    RelayRoute,
    decide_relay_route,
    merge_self_fields,
    render_merge_self_line,
    render_relay_heading,
)
from spirrow_mindwire.conductor.gate_resume import (
    ResumeCandidate,
    ResumeKind,
    ResumeOutcome,
    resume_candidate,
    verify_resume,
)
from spirrow_mindwire.github.client import (
    CiState,
    CiStatus,
    GitHubClient,
    GitHubHTTPError,
    PrMergeFacts,
    PrRef,
    ReviewEvent,
    ReviewInfo,
)
from spirrow_mindwire.naysayer.pr_review import ObjectionParse, parse_objections
from spirrow_mindwire.pr_event_advance.decide import PR_EVENT_RELAY_AUTHOR
from spirrow_mindwire.value_objects import Role

_PR = "acme/widgets#7"
_PR_REF = PrRef(owner="acme", repo="widgets", number=7)
_SHA = "8a8b283a0f0e0d0c0b0a09080706050403020100"
_OTHER_SHA = "1111111111111111111111111111111111111111"
_MERGE_COMMIT = "9999999999999999999999999999999999999999"
_GATE_LOGIN = "spirrowgames-ops"

_NO_ADVISORY = "<!-- mindwire:objections v1 -->\n```json\n[]\n```"
_ADVISORY = (
    "<!-- mindwire:objections v1 -->\n```json\n"
    '[{"class": "structure", "where": "core.py", "evidence": "a nit"}]\n```'
)


def _merge_relay(
    sha: str = _SHA,
    *,
    nxt: str = "Heisenberg",
    line_pr: str = _PR,
    line_head: str | None = None,
    extra_line: bool = False,
    with_line: bool = True,
) -> str:
    """A MERGE-route relay as ``orchestrator._post_design_relay`` writes it (D3 / D5)."""
    merge_self = render_merge_self_line(line_pr, line_head or sha) if with_line else ""
    if extra_line:
        merge_self = f"{merge_self}\n{render_merge_self_line(line_pr, line_head or sha)}"
    return (
        f"{render_relay_heading(_PR, sha)}\n\n"
        "VERDICT: approve (ci=success)\n\n"
        f"critique body\n\n{_NO_ADVISORY}\n\n"
        f"<!-- mindwire:verdict head_sha={sha} event=APPROVE -->\n\n"
        f"{merge_self}\n{MERGE_SELF_INSTRUCTION}\nNEXT: {nxt}"
    )


def _review_body(
    *, sha: str = _SHA, event: str = "APPROVE", objections: str | None = _NO_ADVISORY
) -> str:
    block = f"{objections}\n\n" if objections is not None else ""
    return f"critique body\n\n{block}<!-- mindwire:verdict head_sha={sha} event={event} -->"


def _review(
    state: str = "APPROVED",
    *,
    sha: str = _SHA,
    login: str = _GATE_LOGIN,
    body: str | None = None,
    at: str = "2026-12-07T10:00:00Z",
) -> ReviewInfo:
    return ReviewInfo(
        login=login,
        state=state,
        commit_id=sha,
        submitted_at=at,
        body=_review_body(sha=sha) if body is None else body,
    )


def _facts(
    *,
    state: str = "open",
    merged: bool = False,
    head: str = _SHA,
    base: str = "develop",
    merge_commit: str | None = _MERGE_COMMIT,
) -> PrMergeFacts:
    return PrMergeFacts(
        state=state, merged=merged, head_sha=head, base_ref=base, merge_commit_sha=merge_commit
    )


class _Merge:
    """``MergeFactsSource`` fake: PR facts and a CI status, each an answer or an exception."""

    def __init__(
        self,
        facts: PrMergeFacts | Exception | None = None,
        ci: CiStatus | Exception | None = None,
    ) -> None:
        self.facts = _facts() if facts is None else facts
        self.ci = CiStatus(state=CiState.SUCCESS, head_sha=_SHA, failing=[]) if ci is None else ci
        self.ci_asked = 0

    async def fetch_pr_merge_facts_strict(self, pr: PrRef) -> PrMergeFacts:
        if isinstance(self.facts, Exception):
            raise self.facts
        return self.facts

    async def fetch_ci_status(self, pr: PrRef) -> CiStatus:
        self.ci_asked += 1
        if isinstance(self.ci, Exception):
            raise self.ci
        return self.ci


class _Reviews:
    def __init__(self, reviews: list[ReviewInfo] | Exception | None = None) -> None:
        self.reviews = [_review()] if reviews is None else reviews

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        if isinstance(self.reviews, Exception):
            raise self.reviews
        return list(self.reviews)

    async def fetch_pr_head_sha_strict(self, pr: PrRef) -> str:
        return _SHA


def _candidate(sha: str = _SHA) -> ResumeCandidate:
    return ResumeCandidate(kind=ResumeKind.MERGE, pr=_PR_REF, head_sha=sha)


async def _verify(merge: Any = None, reviews: Any = None) -> Any:
    return await verify_resume(
        _candidate(),
        rollup_source=None,
        review_source=_Reviews() if reviews is None else reviews,
        review_login=_GATE_LOGIN,
        head_source=None,
        merge_source=_Merge() if merge is None else merge,
    )


# --------------------------------------------------------------------------- #
# The candidate (noise rejection only)
# --------------------------------------------------------------------------- #


def test_merge_self_fields_reads_back_what_the_relay_writer_renders() -> None:
    assert merge_self_fields(render_merge_self_line(_PR, _SHA.upper())) == [(_PR, _SHA)]
    assert merge_self_fields(f"  {render_merge_self_line(_PR, _SHA)}") == []  # not column zero
    assert merge_self_fields("MERGE-SELF: pr=acme/widgets#7 — no head") == []


def test_a_production_merge_relay_is_a_merge_candidate() -> None:
    candidate = resume_candidate(author=RELAY_AUTHOR, body=_merge_relay(), names_implementer=True)
    assert candidate == _candidate()


@pytest.mark.parametrize(
    ("author", "body", "names_implementer"),
    [
        pytest.param("Heisenberg", _merge_relay(), True, id="other-author"),
        pytest.param(RELAY_AUTHOR, _merge_relay(nxt="human"), False, id="names-human"),
        pytest.param(RELAY_AUTHOR, _merge_relay(with_line=False), True, id="no-merge-self-line"),
        pytest.param(RELAY_AUTHOR, _merge_relay(extra_line=True), True, id="two-merge-self-lines"),
        pytest.param(RELAY_AUTHOR, _merge_relay(line_pr="acme/widgets#8"), True, id="other-pr"),
        pytest.param(RELAY_AUTHOR, _merge_relay(line_head=_OTHER_SHA), True, id="head-not-footer"),
    ],
)
def test_what_is_not_a_merge_candidate(author: str, body: str, names_implementer: bool) -> None:
    assert resume_candidate(author=author, body=body, names_implementer=names_implementer) is None


# --------------------------------------------------------------------------- #
# verify_resume for MERGE
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_verified_when_open_same_head_auto_base_approved_no_advisory_ci_green() -> None:
    check = await _verify()
    assert check.outcome is ResumeOutcome.VERIFIED
    assert check.pr_head == _SHA


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("merge", "reviews", "detail"),
    [
        pytest.param(_Merge(_facts(base="main")), None, "base_not_auto_merge", id="base-main"),
        pytest.param(_Merge(_facts(state="closed")), None, "closed_unmerged", id="closed-unmerged"),
        pytest.param(
            _Merge(_facts(state="closed", merged=True, head=_OTHER_SHA)),
            None,
            "merged_at_other_head",
            id="merged-other-head",
        ),
        pytest.param(None, _Reviews([]), "no_gate_review_on_head", id="no-review"),
        pytest.param(
            None,
            _Reviews([_review(login="someone-else")]),
            "no_gate_review_on_head",
            id="review-by-other-login",
        ),
        pytest.param(
            None,
            _Reviews([_review("COMMENTED")]),
            "latest_gate_review_is_commented",
            id="comment-fallback",
        ),
        pytest.param(
            None,
            _Reviews(
                [
                    _review(at="2026-12-07T10:00:00Z"),
                    _review(
                        "CHANGES_REQUESTED",
                        body=_review_body(event="REQUEST_CHANGES"),
                        at="2026-12-07T11:00:00Z",
                    ),
                ]
            ),
            "latest_gate_review_is_changes_requested",
            id="later-rc",
        ),
        pytest.param(
            None,
            _Reviews([_review(body=_review_body(objections=_ADVISORY))]),
            "gate_review_carries_advisory",
            id="advisory",
        ),
        pytest.param(
            None,
            _Reviews([_review(body="approved, no footer")]),
            "gate_review_footer_mismatch",
            id="no-footer",
        ),
        pytest.param(
            None,
            _Reviews([_review(body=_review_body(sha=_OTHER_SHA))]),
            "gate_review_footer_mismatch",
            id="footer-other-head",
        ),
        pytest.param(
            _Merge(ci=CiStatus(state=CiState.FAILURE, head_sha=_SHA, failing=["CI"])),
            None,
            "ci_failure",
            id="ci-red",
        ),
    ],
)
async def test_contradicted(merge: Any, reviews: Any, detail: str) -> None:
    check = await _verify(merge, reviews)
    assert check.outcome is ResumeOutcome.CONTRADICTED
    assert check.detail == detail


@pytest.mark.anyio
async def test_the_relay_text_is_never_the_advisory_source() -> None:
    # The relay body says "no advisory" (``_merge_relay`` carries ``[]``); GitHub's review body
    # carries one. The review decides (msg-11392: the relay body is forgeable).
    check = await _verify(reviews=_Reviews([_review(body=_review_body(objections=_ADVISORY))]))
    assert check.outcome is ResumeOutcome.CONTRADICTED


@pytest.mark.anyio
async def test_unwired_sources_are_contradicted() -> None:
    no_merge = await verify_resume(
        _candidate(),
        rollup_source=None,
        review_source=_Reviews(),
        review_login=_GATE_LOGIN,
        merge_source=None,
    )
    assert (no_merge.outcome, no_merge.detail) == (
        ResumeOutcome.CONTRADICTED,
        "merge_source_not_wired",
    )
    no_reviews = await verify_resume(
        _candidate(),
        rollup_source=None,
        review_source=None,
        review_login=_GATE_LOGIN,
        merge_source=_Merge(),
    )
    assert no_reviews.detail == "review_source_not_wired"


_502 = GitHubHTTPError("GET returned 502", status_code=502)


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("merge", "reviews"),
    [
        pytest.param(_Merge(_502), None, id="pr-read-raises"),
        pytest.param(None, _Reviews(_502), id="reviews-raise"),
        pytest.param(_Merge(ci=_502), None, id="ci-raises"),
        pytest.param(
            _Merge(ci=CiStatus(state=CiState.PENDING, head_sha=_SHA, failing=[])),
            None,
            id="ci-pending",
        ),
        pytest.param(
            _Merge(ci=CiStatus(state=CiState.UNKNOWN, head_sha=None, failing=[])),
            None,
            id="ci-unknown",
        ),
    ],
)
async def test_unavailable(merge: Any, reviews: Any) -> None:
    assert (await _verify(merge, reviews)).outcome is ResumeOutcome.UNAVAILABLE


@pytest.mark.anyio
async def test_stale_when_the_pr_or_ci_head_moved() -> None:
    moved = await _verify(_Merge(_facts(head=_OTHER_SHA)))
    assert (moved.outcome, moved.pr_head) == (ResumeOutcome.STALE, _OTHER_SHA)
    ci_moved = await _verify(
        _Merge(ci=CiStatus(state=CiState.SUCCESS, head_sha=_OTHER_SHA, failing=[]))
    )
    assert ci_moved.outcome is ResumeOutcome.STALE


@pytest.mark.anyio
async def test_already_merged_at_the_reviewed_head() -> None:
    merge = _Merge(_facts(state="closed", merged=True))
    check = await _verify(merge, _Reviews(_502))
    assert check.outcome is ResumeOutcome.ALREADY_MERGED
    assert check.merge_commit == _MERGE_COMMIT
    # Nothing past the merged fact is read: the reviews source would have raised.
    assert merge.ci_asked == 0


@pytest.mark.anyio
@pytest.mark.parametrize("base", ["develop", "main", "release/1.0"])
@pytest.mark.parametrize("ci_state", list(CiState))
@pytest.mark.parametrize(
    "objections", [_NO_ADVISORY, None, _ADVISORY], ids=["empty", "missing", "advisory"]
)
async def test_verified_iff_d4_routes_merge_on_the_same_facts(
    base: str, ci_state: CiState, objections: str | None
) -> None:
    # Einstein's go: the MERGE resume's conditions match the ordinary path. The relay writer's
    # ``decide_relay_route`` on the same facts — with the advisory history unread (``None``),
    # because the resume does not re-count it — answers MERGE exactly when the resume VERIFIES.
    # (With a readable history D4 also merges an advisory APPROVE after one triage turn; the
    # resume never does, so it is never wider than D4.)
    review_body = _review_body(objections=objections)
    check = await _verify(
        _Merge(_facts(base=base), CiStatus(state=ci_state, head_sha=_SHA, failing=[])),
        _Reviews([_review(body=review_body)]),
    )
    route = decide_relay_route(
        ReviewEvent.APPROVE,
        parse_objections(review_body).status,
        None,
        "Heisenberg",
        base,
        ci_state,
    )
    assert (check.outcome is ResumeOutcome.VERIFIED) == (route is RelayRoute.MERGE)
    assert (check.outcome is ResumeOutcome.VERIFIED) <= (base in AUTO_MERGE_BASES)


def test_the_advisory_fixture_really_parses_as_an_advisory() -> None:
    assert parse_objections(_review_body(objections=_ADVISORY)).status is ObjectionParse.OK
    assert parse_objections(_review_body()).status is ObjectionParse.EMPTY


# --------------------------------------------------------------------------- #
# The conductor
# --------------------------------------------------------------------------- #


def _thread(body: str, author: str = RELAY_AUTHOR) -> _FakeChatroomMcp:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Heisenberg", content=f"opened the PR\n\nNEXT: pr-review {_PR}")
    mcp.seed(author=author, content=body)
    return mcp


def _dispatcher(mcp: _FakeChatroomMcp) -> _ScriptedDispatcher:
    return _ScriptedDispatcher(
        mcp,
        {
            Role.IMPLEMENTER: ["merged into develop\n\nNEXT: Bohr"],
            Role.PROPOSER: ["noted\n\nNEXT: human"],
            Role.NAYSAYER: ["review\n\nNEXT: human"],
        },
    )


def _conductor(
    mcp: _FakeChatroomMcp,
    disp: _ScriptedDispatcher,
    *,
    merge: Any,
    reviews: Any = None,
    roster: Mapping[str, Role] = _ROSTER,
    gate_only: bool = False,
    rollups: Any = None,
) -> Conductor:
    reads = _Reviews() if reviews is None else reviews
    return Conductor(
        mcp=mcp,
        dispatcher=disp,
        thread_ref=_thread_ref(),
        roster=roster,
        naysayer_identity="Einstein",
        rollup_source=rollups,
        review_source=reads,
        head_source=reads,
        merge_source=merge,
        review_login=_GATE_LOGIN,
        gate_only=gate_only,
        max_rounds=1,
    )


@pytest.mark.anyio
async def test_verified_merge_relay_dispatches_the_implementer_not_guard_i() -> None:
    # The lexora msg-1315 → msg-1326 reproduction: the same head now resumes the implementer.
    mcp = _thread(_merge_relay())
    disp = _dispatcher(mcp)
    await _conductor(mcp, disp, merge=_Merge()).run()
    assert disp.dispatches[0] == (Role.IMPLEMENTER, "m2")
    assert Role.NAYSAYER not in [role for role, _ in disp.dispatches]
    # No guard-(i) write-back and no gate notice: the posts are exactly the implementer's own
    # and then the D3 round_cap notice (msg-11626; the run is capped at one round on the
    # implementer's ROLE handoff).
    assert len(mcp.posts) == 2
    assert mcp.posts[0]["author"] == "Heisenberg"
    assert _is_new_notice(mcp.posts[1], StopReason.ROUND_CAP)
    assert all("guard (i)" not in str(post["content"]) for post in mcp.posts)


@pytest.mark.anyio
async def test_already_merged_posts_the_fact_to_the_proposer_and_starts_nobody() -> None:
    mcp = _thread(_merge_relay())
    disp = _dispatcher(mcp)
    outcome = await _conductor(mcp, disp, merge=_Merge(_facts(state="closed", merged=True))).run()
    assert outcome.stop_reason is StopReason.PR_SETTLED
    assert disp.dispatches == []
    assert disp.spawns == []
    assert len(mcp.posts) == 1
    post = mcp.posts[0]
    assert post["author"] == PR_EVENT_RELAY_AUTHOR
    body = post["content"]
    assert _PR in body and _SHA in body and _MERGE_COMMIT in body
    assert body.rstrip().splitlines()[-1] == "NEXT: Bohr"
    assert outcome.last_msg_id not in (None, "m2")  # the notice is the new head
    # The notice is not itself a resume candidate (another author; it names the proposer).
    assert resume_candidate(author=post["author"], body=body, names_implementer=True) is None


@pytest.mark.anyio
async def test_already_merged_with_no_proposer_uses_the_operator_form() -> None:
    mcp = _thread(_merge_relay())
    disp = _dispatcher(mcp)
    roster = {"Heisenberg": Role.IMPLEMENTER, "Einstein": Role.NAYSAYER}
    await _conductor(
        mcp, disp, merge=_Merge(_facts(state="closed", merged=True)), roster=roster
    ).run()
    assert disp.dispatches == []
    assert mcp.posts[0]["content"].rstrip().splitlines()[-1] == "NEXT: human"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "merge",
    [
        pytest.param(_Merge(_facts(base="main")), id="contradicted-base-main"),
        pytest.param(None, id="merge-source-not-wired"),
    ],
)
async def test_contradicted_or_unwired_falls_through_to_guard_i(
    merge: Any, caplog: pytest.LogCaptureFixture
) -> None:
    mcp = _thread(_merge_relay())
    disp = _dispatcher(mcp)
    with caplog.at_level(logging.WARNING):
        await _conductor(mcp, disp, merge=merge).run()
    assert Role.IMPLEMENTER not in [role for role, _ in disp.dispatches]
    assert "conductor.gate_resume.unverified" in caplog.text


@pytest.mark.anyio
async def test_unavailable_retries_silently() -> None:
    mcp = _thread(_merge_relay())
    disp = _dispatcher(mcp)
    outcome = await _conductor(mcp, disp, merge=_Merge(_502)).run()
    assert outcome.stop_reason is StopReason.RESUME_RETRY
    assert mcp.posts == []
    assert disp.spawns == []


def test_gate_only_slices_a_merge_relay_only_when_the_merge_source_is_wired(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # Bohr msg-11390: MERGE relays join the gate-only slice; "sliced but not resumable" stays
    # impossible because the slice requires the source the next tick's check reads.
    relay = {"msg_id": "m9", "author": RELAY_AUTHOR, "content": _merge_relay()}
    mcp = _thread("x", author="Bohr")

    class _AnyRollup:
        async def fetch_check_rollup(self, pr: PrRef) -> None:
            return None

    wired = _conductor(mcp, _dispatcher(mcp), merge=_Merge(), gate_only=True, rollups=_AnyRollup())
    assert wired._slices_before_implementer(relay) is True
    unwired = _conductor(mcp, _dispatcher(mcp), merge=None, gate_only=True, rollups=_AnyRollup())
    with caplog.at_level(logging.INFO):
        assert unwired._slices_before_implementer(relay) is False
    assert "conductor.gate_only.ignored reason=resume_unavailable" in caplog.text


# --------------------------------------------------------------------------- #
# The REST read
# --------------------------------------------------------------------------- #


def _client(handler: Any) -> GitHubClient:
    return GitHubClient("tok", transport=httpx.MockTransport(handler))


@pytest.mark.anyio
async def test_fetch_pr_merge_facts_strict_reads_one_rest_get() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        return httpx.Response(
            200,
            json={
                "state": "closed",
                "merged": True,
                "head": {"sha": _SHA},
                "base": {"ref": "develop"},
                "merge_commit_sha": _MERGE_COMMIT,
            },
        )

    async with _client(handler) as client:
        facts = await client.fetch_pr_merge_facts_strict(_PR_REF)
    assert facts == PrMergeFacts(
        state="closed",
        merged=True,
        head_sha=_SHA,
        base_ref="develop",
        merge_commit_sha=_MERGE_COMMIT,
    )
    assert calls == ["/repos/acme/widgets/pulls/7"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "response",
    [
        pytest.param(httpx.Response(403, json={"message": "nope"}), id="refused"),
        pytest.param(httpx.Response(200, json={"state": "open"}), id="no-head"),
        pytest.param(
            httpx.Response(
                200,
                json={
                    "state": "draft",
                    "merged": False,
                    "head": {"sha": "a"},
                    "base": {"ref": "b"},
                },
            ),
            id="unknown-state",
        ),
        pytest.param(
            httpx.Response(200, json={"state": "open", "head": {"sha": "a"}, "base": {"ref": "b"}}),
            id="no-merged",
        ),
    ],
)
async def test_fetch_pr_merge_facts_strict_fails_loud(response: httpx.Response) -> None:
    async with _client(lambda _request: response) as client:
        with pytest.raises(GitHubHTTPError):
            await client.fetch_pr_merge_facts_strict(_PR_REF)


def _null_field_payloads() -> list[Any]:
    good_head = {"sha": _SHA}
    good_base = {"ref": "develop"}
    return [
        pytest.param({"sha": None}, good_base, id="null-head-sha"),
        pytest.param(good_head, {"ref": None}, id="null-base-ref"),
        pytest.param({"sha": None}, {"ref": None}, id="both-null"),
        pytest.param({"sha": 123}, good_base, id="non-string-head-sha"),
        pytest.param(good_head, {"ref": ""}, id="empty-base-ref"),
    ]


@pytest.mark.anyio
@pytest.mark.parametrize(("head", "base"), _null_field_payloads())
async def test_merge_facts_reader_rejects_null_head_or_base(
    head: dict[str, Any], base: dict[str, Any]
) -> None:
    """PR #672 gate round 1: ``str(None)`` must not pass as a head or base fact."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "state": "open",
                "merged": False,
                "head": head,
                "base": base,
                "merge_commit_sha": None,
            },
        )

    async with _client(handler) as client:
        with pytest.raises(GitHubHTTPError):
            await client.fetch_pr_merge_facts_strict(_PR_REF)


@pytest.mark.anyio
@pytest.mark.parametrize(("head", "base"), _null_field_payloads())
async def test_a_null_head_or_base_is_unavailable_not_contradicted(
    head: dict[str, Any], base: dict[str, Any]
) -> None:
    """End to end through the real reader: an unreadable fact retries, never routes to human."""

    def handler(_request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "state": "open",
                "merged": False,
                "head": head,
                "base": base,
                "merge_commit_sha": None,
            },
        )

    async with _client(handler) as client:
        result = await _verify(merge=client)
    assert result.outcome is ResumeOutcome.UNAVAILABLE
