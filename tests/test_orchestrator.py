"""Tests for the PR-review orchestrator (WIRING_ALLOWLIST_SPEC §A.2 → ADR-19 driver-化).

A fake :class:`McpToolCaller` + a fake :class:`NaysayerPrReviewDriver` exercise thread creation,
number derivation, and that ``fire_pr_review`` **drives the driver directly** (parses the PR ref,
posts the critique to the thread, returns the outcome). ``require_ci_success`` (the L2 merge gate)
and ``ChatroomWatcher.add_watch`` (the standing role watches) are tested directly.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from spirrow_mindwire.conductor.gate_records import (
    MERGE_WAIT_LINE,
    RELAY_AUTHOR,
    RelayRoute,
    render_relay_heading,
    verdict_heads,
)
from spirrow_mindwire.github.client import CiState, CiStatus, PrRef, ReviewEvent, ReviewInfo
from spirrow_mindwire.magickit.client import MagickitMcpError, raise_if_envelope
from spirrow_mindwire.magickit.watcher import ChatroomWatcher, WatchSpec
from spirrow_mindwire.naysayer.pr_review import PostCritique, PrReviewOutcome
from spirrow_mindwire.orchestrator import (
    MergeBlockedError,
    PrReviewOrchestrator,
    ThreadIdCollisionError,
    require_ci_success,
)
from spirrow_mindwire.ulid_util import new_ulid
from spirrow_mindwire.value_objects import Role, SessionHandle, ThreadRef

_TS = datetime(2026, 5, 23, tzinfo=UTC)

_DESIGN_THREAD = "T-some-design-thread"
# Threads _FakeMcp answers as live. The second one is load-bearing, not decoration: it is a real
# design thread registered in the live sweep list whose id starts with the ledger prefix.
_LIVE_DESIGN_THREADS = frozenset({_DESIGN_THREAD, "T-pr-review-threads-outlive-their-prs"})


async def _fire(
    orch: PrReviewOrchestrator,
    *,
    project: str,
    pr_ref: str,
    design_thread: str = _DESIGN_THREAD,
    implementer: str | None = None,
) -> tuple[ThreadRef, PrReviewOutcome]:
    """``fire_pr_review`` with the required relay destination (D-1) defaulted.

    Also defaults ``implementer=None`` — the fail-safe route
    (T-hand-fired-gate-cannot-name-the-implementer msg-3885 D-3 made it a no-default kwarg on the
    production signature, but tests that pin unrelated behaviour supply the honest ``None``).
    """
    ref, outcome, _relay = await orch.fire_pr_review(
        project=project, pr_ref=pr_ref, design_thread=design_thread, implementer=implementer
    )
    return ref, outcome


def _error_envelope(error_type: str, message: str, **details: Any) -> dict[str, Any]:
    """A failed chatroom call, shaped the way the live far end actually answers.

    **Measured, not imagined** (2026-08-16, ``http://{{IP_SERVICES}}:8117/mcp``, via
    :class:`StreamableHttpChatroomMcp` — the same client production uses)::

        chatroom_get_thread(thread_id="T-probe-definitely-not-a-thread-20260816")
        -> {"error_type": "ChatroomNotFoundError",
            "error": "Thread '...' not found in project 'spirrow-mindwire'",
            "details": {"project": "...", "thread_id": "..."}}

        chatroom_open_thread(thread_id=<one that exists>)
        -> {"error_type": "ChatroomIntegrityError",
            "error": "Thread '...' already exists in project 'spirrow-mindwire'", ...}

        chatroom_post_message(thread_id=<one that does not>)
        -> {"error_type": "ChatroomNotFoundError", "error": "Thread '...' not found ...", ...}

    All three come back as an ordinary **success** response carrying an error
    envelope: ``isError`` is not set, so :func:`parse_tool_result` finds JSON and
    returns it, and nothing raises. This fake said the opposite -- it raised on an
    unknown id, with a comment asserting "the far end says so by raising" that had
    never been checked against the far end. Every test here passed against a
    contract that does not exist, which is why 27 green tests did not notice that
    the gate refused every PR without a pre-existing ledger thread.

    ``chatroom_open_thread``'s own MCP docstring states the real contract in as
    many words: *"On success: {...}. On failure: conclair error envelope
    {"error_type": ...}"*.
    """
    return {"error_type": error_type, "error": message, "details": dict(details)}


def _not_found(arguments: dict[str, Any]) -> dict[str, Any]:
    """The envelope conclair returns for a thread id that is not there."""
    thread_id = arguments["thread_id"]
    project = arguments["project"]
    return _error_envelope(
        "ChatroomNotFoundError",
        f"Thread '{thread_id}' not found in project '{project}'",
        project=project,
        thread_id=thread_id,
    )


def _already_exists(thread_id: str, project: str = "p") -> dict[str, Any]:
    """The envelope conclair returns when ``chatroom_open_thread`` hits a taken id."""
    return _error_envelope(
        "ChatroomIntegrityError",
        f"Thread '{thread_id}' already exists in project '{project}'",
        project=project,
        thread_id=thread_id,
    )


class _FakeMcp:
    """Records call_tool invocations; returns programmed results by tool name.

    Mimics the *client boundary*, not the raw transport. Production goes
    :class:`StreamableHttpChatroomMcp.call_tool` → :func:`parse_tool_result` →
    :func:`raise_if_envelope`, so any scripted payload shaped like a conclair
    error envelope is elevated to :class:`MagickitMcpError` **here**, before
    the caller sees it — otherwise the fake advertises a contract the live
    server does not (the exact regression #150 shipped past). Explicit
    ``raise_on`` still exists for transport failures, which occur before a
    payload exists at all.
    """

    def __init__(
        self,
        results: dict[str, Any] | None = None,
        raise_on: dict[str, Exception] | None = None,
    ) -> None:
        self._results = results or {}
        self._raise_on = raise_on or {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if name in self._raise_on:
            # Reserved for what really does raise: a transport failure, which the
            # client wraps in MagickitMcpError before any payload exists. A refusal
            # by conclair is not that -- it arrives as a payload (see _error_envelope).
            raise self._raise_on[name]
        if name == "chatroom_get_thread" and arguments["thread_id"] in _LIVE_DESIGN_THREADS:
            # D-2(c) refuses a destination that is not there, so these have to answer as live.
            # They carry no PR ref: a design thread is not a ledger.
            payload: Any = {"thread": {"title": "design"}, "messages": []}
        elif name == "chatroom_get_thread" and name not in self._results:
            # A thread nobody programmed is a thread that is not there, and the far end
            # says so with an envelope inside a success response — which the client
            # then elevates to MagickitMcpError before the caller sees it.
            payload = _not_found(arguments)
        else:
            result = self._results.get(name, {})
            # A programmed result may be a callable so one fake can answer
            # `chatroom_get_thread` differently per thread_id (which is the whole
            # point of the collision tests below).
            payload = result(arguments) if callable(result) else result
        # The three branches above assign rather than return so they all converge on this single
        # choke point (see class docstring); an early return skips it and re-ships #150.
        raise_if_envelope(payload)
        return payload

    def args_for(self, name: str) -> dict[str, Any]:
        return next(args for n, args in self.calls if n == name)


class _FakeDriver:
    """Records the reviewed PR + posts a critique via the callback; returns a fixed outcome."""

    def __init__(self, outcome: PrReviewOutcome | None = None) -> None:
        self.reviewed: list[PrRef] = []
        self.closed = False
        self._outcome = outcome or PrReviewOutcome(
            verdict=ReviewEvent.APPROVE,
            body="LGTM\n\nVERDICT: APPROVE",
            ci_state=CiState.SUCCESS,
            head_sha="sha1",
        )

    async def review(
        self,
        pr: PrRef,
        *,
        post_critique: PostCritique,
        read_review_thread: Any = None,
    ) -> PrReviewOutcome:
        self.reviewed.append(pr)
        # The orchestrator supplies ``read_review_thread`` for the chatroom-replay pass
        # (T-gate-review-submit-failure-handling DESIGN v3 §3-3). The fake ignores it —
        # tests here assert on the post→outcome path, not on replay behaviour (which is
        # covered end-to-end in tests/test_pr_review_driver.py).
        _ = read_review_thread
        await post_critique(self._outcome.body)
        return self._outcome

    async def aclose(self) -> None:
        self.closed = True


@pytest.mark.anyio
async def test_fire_pr_review_thread_id_is_pr_derived() -> None:
    # Tier C decide msg-459: the thread id is deterministic from the PR number (no max+1 numbering).
    mcp = _FakeMcp()
    driver = _FakeDriver()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    ref, outcome = await _fire(orch, project="spirrow-mindwire", pr_ref="org/repo#42")
    assert ref.thread_id == "T-pr-review-repo-42"
    assert ref.project_id == "spirrow-mindwire"
    args = mcp.args_for("chatroom_open_thread")
    assert args["thread_id"] == "T-pr-review-repo-42"
    assert args["owner"] == "orchestrator"
    assert "org/repo#42" in args["propose_content"]
    assert "pr-review" in args["tags"]
    # The driver was driven with the parsed PR ref, and its critique was posted to the thread.
    assert driver.reviewed == [PrRef("org", "repo", 42)]
    post = mcp.args_for("chatroom_post_message")
    assert post["thread_id"] == "T-pr-review-repo-42"
    assert post["content"] == outcome.body
    assert post["author"] == "naysayer-pr-review"


@pytest.mark.anyio
async def test_fire_pr_review_critique_names_the_naysayer_role() -> None:
    """D-1 (T-dispatched-turn-gets-one-message): the Tier B verdict must claim its role.

    Measured on the live corpus 2026-08-16: 346/346 ``naysayer-pr-review`` posts
    recorded ``role: null``. This is the gate's own verdict message -- the one post
    whose authorship the loop's carve-outs are named after -- so it was the least
    armed and the most load-bearing at the same time.

    What this test can prove is that the harness *sends* the role. Whether conclair
    RECORDS it depends on ``naysayer-pr-review`` being a registered identity with
    ``naysayer`` in its allowed_roles; an unregistered author has the unverified role
    dropped and the message posted anyway. That half is a magickit-side fact and is
    verified by reading a posted message back, not here.
    """
    mcp = _FakeMcp()
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    await _fire(orch, project="p", pr_ref="o/r#7")
    post = mcp.args_for("chatroom_post_message")
    assert post["role"] == Role.NAYSAYER.value


@pytest.mark.anyio
async def test_fire_pr_review_returns_driver_outcome() -> None:
    outcome = PrReviewOutcome(
        verdict=ReviewEvent.REQUEST_CHANGES,
        body="bug\n\nVERDICT: REQUEST_CHANGES",
        ci_state=CiState.SUCCESS,
        head_sha="sha9",
    )
    orch = PrReviewOrchestrator(_FakeMcp(), driver=_FakeDriver(outcome))  # type: ignore[arg-type]
    _ref, got = await _fire(orch, project="p", pr_ref="o/r#7")
    assert got is outcome


@pytest.mark.anyio
async def test_fire_pr_review_unparseable_ref_raises() -> None:
    orch = PrReviewOrchestrator(_FakeMcp(), driver=_FakeDriver())  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="unparseable PR ref"):
        await _fire(orch, project="p", pr_ref="not a pr ref")


@pytest.mark.anyio
async def test_orchestrator_aclose_closes_driver() -> None:
    # Tier B #93 round-4: the driver is orchestrator-held (not registry-registered), so the loop
    # teardown closes it via the orchestrator.
    driver = _FakeDriver()
    orch = PrReviewOrchestrator(_FakeMcp(), driver=driver)  # type: ignore[arg-type]
    await orch.aclose()
    assert driver.closed


def _thread_payload(pr_ref: str, *, title: str | None = None) -> dict[str, Any]:
    """What ``chatroom_get_thread`` returns for a review thread the driver opened.

    Shaped like conclair's ``ThreadView``: the thread names its opening msg in
    ``created_by_msg`` (required there -- "the thread's first msg (the propose);
    it never changes") and every msg carries its ``type``. Both are things the
    far end always sends and the caller is entitled to use, so a payload without
    them is not a smaller answer, it is one the server cannot give.
    """
    return {
        "thread": {
            "title": f"PR review (develop→main) — {pr_ref}" if title is None else title,
            "status": "active",
            "created_by_msg": "msg-001",
        },
        "messages": [
            {
                "msg_id": "msg-001",
                "type": "propose",
                "content": f"naysayer review request — PR {pr_ref}",
            }
        ],
    }


def _existing_threads(
    threads: dict[str, dict[str, Any]],
) -> Callable[[dict[str, Any]], dict[str, Any]]:
    """A ``chatroom_get_thread`` stub: known ids answer, unknown ids answer like conclair.

    "Like conclair" used to mean *raising* on an unknown id. It does not: the far
    end returns a :func:`_error_envelope` inside a success response, and the
    difference is the whole of the regression this stub failed to catch.

    ``mode`` is answered the way conclair answers it (``api/threads.py``): a
    ``summary`` of a **resolved** thread carries only its ``decide`` msgs, and
    every other status returns the whole list whatever the mode. The stub reacts
    to the mode the caller asks for rather than always returning everything --
    otherwise the caller's choice of mode has no consequence here, and a mode
    that hides the message the caller depends on can only be discovered in
    production.
    """

    def _get(arguments: dict[str, Any]) -> dict[str, Any]:
        thread_id = arguments["thread_id"]
        if thread_id not in threads:
            return _not_found(arguments)
        payload = threads[thread_id]
        thread: dict[str, Any] = payload.get("thread", {})
        if arguments.get("mode") != "summary" or thread.get("status") != "resolved":
            return payload
        messages: list[dict[str, Any]] = payload.get("messages", [])
        return {**payload, "messages": [m for m in messages if m.get("type") == "decide"]}

    return _get


@pytest.mark.anyio
async def test_a_re_review_posts_into_the_existing_thread_without_reopening_it() -> None:
    """Re-firing an open PR is the ordinary path, and it costs one read (msg-459 idempotence).

    Resolving the id already proved the thread is there and is this PR's. Opening
    it anyway -- to be told "already exists", then re-reading the same thread to
    learn whose it is -- spends three round-trips to relearn the first answer, and
    makes every re-review indistinguishable from the race the handler exists for.
    The programmed ``chatroom_open_thread`` refusal below is what the far end would
    say if the open were attempted; the point of the test is that it never is.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads({"T-pr-review-r-7": _thread_payload("o/r#7")}),
            "chatroom_open_thread": _already_exists("T-pr-review-r-7"),
        },
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _outcome = await _fire(orch, project="p", pr_ref="o/r#7")
    assert ref.thread_id == "T-pr-review-r-7"
    # reads: resolve the ledger id, check the relay destination exists (D-2c, pre-payment), then
    # read the design thread's head for the A-1 preflight (T3, also pre-payment).
    # writes: the critique into the ledger, the verdict into the design thread.
    assert [name for name, _ in mcp.calls] == ["chatroom_get_thread"] * 3 + [
        "chatroom_post_message"
    ] * 2


# ---------- repo-qualified thread ids (T-pr-review-thread-id-not-repo-qualified) ---------- #


@pytest.mark.anyio
async def test_thread_id_carries_the_repo_case_folded() -> None:
    # The repo is part of the id, and `Spirrow-VoxelWorld` / `spirrow-voxelworld` are the
    # same repo -- case must not be able to open two ledgers for one PR.
    mcp = _FakeMcp()
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="SpirrowGames/Spirrow-VoxelWorld#12")
    assert ref.thread_id == "T-pr-review-spirrow-voxelworld-12"


@pytest.mark.anyio
async def test_another_repos_pr_with_the_same_number_gets_its_own_thread() -> None:
    """The regression: PR numbers are unique per repo, thread ids were not.

    ``Spirrow-VoxelWorld#12`` already owns the unqualified ``T-pr-review-12``. Firing
    the gate for ``spirrow-conclair#12`` must not append its critique there -- which is
    what the unconditional "already exists" swallow used to do, silently.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {"T-pr-review-12": _thread_payload("SpirrowGames/Spirrow-VoxelWorld#12")}
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="SpirrowGames/spirrow-conclair#12")
    assert ref.thread_id == "T-pr-review-spirrow-conclair-12"
    written_to = {
        args["thread_id"]
        for name, args in mcp.calls
        if name in ("chatroom_open_thread", "chatroom_post_message")
    }
    assert written_to == {"T-pr-review-spirrow-conclair-12", _DESIGN_THREAD}


@pytest.mark.anyio
async def test_a_pr_already_mid_review_keeps_its_unqualified_thread() -> None:
    # Legacy bridge: a gate that already opened `T-pr-review-10` for THIS PR keeps
    # writing there, rather than sprouting a second ledger halfway through a review.
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {"T-pr-review-10": _thread_payload("SpirrowGames/spirrow-conclair#10")}
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="SpirrowGames/spirrow-conclair#10")
    assert ref.thread_id == "T-pr-review-10"


@pytest.mark.anyio
async def test_an_unidentifiable_thread_at_the_legacy_id_is_not_reused() -> None:
    # A thread whose title and messages name no PR is not this PR's, so it is left alone.
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-10": {
                        "thread": {"title": "something a human opened", "status": "active"},
                        "messages": [{"msg_id": "msg-001", "content": "no ref here"}],
                    }
                }
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="o/r#10")
    assert ref.thread_id == "T-pr-review-r-10"


@pytest.mark.anyio
async def test_a_taken_qualified_id_fails_before_the_review_is_paid_for() -> None:
    # If the id cannot be used, nothing should be spent finding out: the check runs
    # before driver.review, so no Gemini judgement is produced and then thrown away.
    driver = _FakeDriver()
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {"T-pr-review-r-9": _thread_payload("other/r#9")}
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with pytest.raises(ThreadIdCollisionError, match="other/r#9"):
        await _fire(orch, project="p", pr_ref="o/r#9")
    assert driver.reviewed == []
    assert all(name == "chatroom_get_thread" for name, _ in mcp.calls)


@pytest.mark.anyio
async def test_an_unidentifiable_thread_on_the_qualified_id_also_fails_before_the_review() -> None:
    """A thread that exists but names no PR occupies the id just the same.

    Reading "cannot tell whose this is" as "nobody's" made the resolve step
    hand the review an id it could not have: the run then paid for a Gemini
    judgement and threw it away at open time, which is precisely the cost
    resolving early exists to avoid. Absent and unreadable are different
    answers; only the first means free.

    (At the *legacy* id the same thread is merely not ours -- see
    `test_an_unidentifiable_thread_at_the_legacy_id_is_not_reused`, which
    proceeds normally. The asymmetry is deliberate.)
    """
    driver = _FakeDriver()
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-r-9": {
                        "thread": {
                            "title": "something a human opened",
                            "status": "resolved",
                            "created_by_msg": "msg-001",
                        },
                        "messages": [
                            {"msg_id": "msg-001", "type": "propose", "content": "no ref here"},
                            {"msg_id": "msg-002", "type": "decide", "content": "closing this"},
                        ],
                    }
                }
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with pytest.raises(ThreadIdCollisionError, match="unidentifiable"):
        await _fire(orch, project="p", pr_ref="o/r#9")
    assert driver.reviewed == []
    assert all(name == "chatroom_get_thread" for name, _ in mcp.calls)


@pytest.mark.anyio
async def test_the_same_pr_spelled_with_different_case_is_not_a_collision() -> None:
    """Case-folding the id without case-folding the comparison is a self-collision.

    The id lower-cases the repo, so both spellings land on one thread -- and the
    chatroom's live titles use both (`Spirrow-VoxelWorld` in the existing gate
    threads, `spirrow-voxelworld` elsewhere). Comparing the refs exactly would
    make the gate declare a PR's own thread to be someone else's and refuse to
    re-fire.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-spirrow-voxelworld-12": _thread_payload(
                        "SpirrowGames/Spirrow-VoxelWorld#12"
                    )
                }
            ),
            "chatroom_open_thread": _already_exists("T-pr-review-spirrow-voxelworld-12"),
        },
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="spirrowgames/spirrow-voxelworld#12")
    assert ref.thread_id == "T-pr-review-spirrow-voxelworld-12"
    # Reused, not refused: the critique still reaches the thread.
    assert mcp.args_for("chatroom_post_message")["thread_id"] == (
        "T-pr-review-spirrow-voxelworld-12"
    )


@pytest.mark.anyio
async def test_a_thread_that_appears_between_resolve_and_open_is_not_written_into() -> None:
    """The swallow is re-checked, not trusted.

    ``_resolve_thread_id`` sees nothing, the review runs, and by the time the thread is
    opened someone else holds the id. "already exists" must not be read as "mine".
    """
    threads: dict[str, dict[str, Any]] = {}

    class _RacingDriver(_FakeDriver):
        async def review(
            self,
            pr: PrRef,
            *,
            post_critique: PostCritique,
            read_review_thread: Any = None,
        ) -> PrReviewOutcome:
            threads["T-pr-review-r-9"] = _thread_payload("other/r#9")  # the race
            return await super().review(
                pr, post_critique=post_critique, read_review_thread=read_review_thread
            )

    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(threads),
            "chatroom_open_thread": _already_exists("T-pr-review-r-9"),
        },
    )
    orch = PrReviewOrchestrator(mcp, driver=_RacingDriver())  # type: ignore[arg-type]
    with pytest.raises(ThreadIdCollisionError, match="other/r#9"):
        await _fire(orch, project="p", pr_ref="o/r#9")
    assert all(name != "chatroom_post_message" for name, _ in mcp.calls)


@pytest.mark.anyio
async def test_a_race_that_opens_this_prs_own_thread_is_still_swallowed() -> None:
    """The idempotent swallow survives -- for the case it was actually meant for.

    Now that the re-review path skips the open entirely, "already exists" can only
    mean the id was free when the review started and was taken while it ran. When
    the taker is another gate for the *same* PR that is still one ledger, and the
    critique belongs in it. This is the branch that used to be exercised (and its
    cost hidden) by every ordinary re-review.
    """
    threads: dict[str, dict[str, Any]] = {}

    class _SamePrRacingDriver(_FakeDriver):
        async def review(
            self,
            pr: PrRef,
            *,
            post_critique: PostCritique,
            read_review_thread: Any = None,
        ) -> PrReviewOutcome:
            threads["T-pr-review-r-9"] = _thread_payload("o/r#9")  # another gate, same PR
            return await super().review(
                pr, post_critique=post_critique, read_review_thread=read_review_thread
            )

    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(threads),
            "chatroom_open_thread": _already_exists("T-pr-review-r-9"),
        },
    )
    orch = PrReviewOrchestrator(mcp, driver=_SamePrRacingDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="o/r#9")
    assert ref.thread_id == "T-pr-review-r-9"
    assert mcp.args_for("chatroom_post_message")["thread_id"] == "T-pr-review-r-9"


@pytest.mark.anyio
async def test_a_pr_mentioned_further_down_the_thread_is_not_its_subject() -> None:
    """A thread names its PR in its title and its opening request, not in its replies.

    Scanning every message for the first ref it could find made the subject depend
    on message order: a critique that happens to mention another PR would redefine
    what the thread is about, and the gate would then report a collision naming
    that other PR. "Unidentifiable" blocks the qualified id just the same -- but
    for the reason that is actually true.
    """
    driver = _FakeDriver()
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-r-9": {
                        "thread": {
                            "title": "a human renamed this",
                            "status": "active",
                            "created_by_msg": "msg-001",
                        },
                        "messages": [
                            {"msg_id": "msg-001", "type": "propose", "content": "no ref here"},
                            {
                                "msg_id": "msg-002",
                                "type": "report",
                                "content": "cf. other/elsewhere#3",
                            },
                        ],
                    }
                }
            )
        },
    )
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with pytest.raises(ThreadIdCollisionError, match="unidentifiable") as excinfo:
        await _fire(orch, project="p", pr_ref="o/r#9")
    assert "other/elsewhere#3" not in str(excinfo.value)
    assert driver.reviewed == []


@pytest.mark.anyio
async def test_a_thread_whose_title_carries_no_ref_is_identified_by_its_request() -> None:
    """The title is not the only place a thread names its PR.

    ``fire_pr_review`` takes a caller-supplied title, so a gate can open a thread
    whose title says nothing about the PR. The review request it posts always
    does -- and without that fallback the PR's own thread would read back as
    unidentifiable and its next gate would refuse to touch it.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-r-7": {
                        "thread": {
                            "title": "nightly gate",
                            "status": "active",
                            "created_by_msg": "msg-001",
                        },
                        "messages": [
                            {
                                "msg_id": "msg-001",
                                "type": "propose",
                                "content": "naysayer review request — PR o/r#7",
                            }
                        ],
                    }
                }
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="o/r#7")
    assert ref.thread_id == "T-pr-review-r-7"
    assert mcp.args_for("chatroom_post_message")["thread_id"] == "T-pr-review-r-7"


@pytest.mark.anyio
async def test_a_title_naming_another_pr_does_not_overrule_the_opening_request() -> None:
    """The title is caller-supplied; the opening request is what the thread was opened as.

    Reading the title first let it win over an opener that disagreed, and the two
    can disagree because only one of them is fixed at open time: ``fire_pr_review``
    takes a caller-supplied title, so a gate fired with a title mentioning some
    other PR ("reviewing the fix for other/elsewhere#99") wrote that PR's ref into
    the title of *this* PR's thread. Every later gate then re-read the title,
    disagreed with the request it had itself posted, and refused the PR its own
    ledger with a ``ThreadIdCollisionError`` naming a PR that had nothing to do
    with it -- permanently, since nothing ever rewrites the title back.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-r-7": {
                        "thread": {
                            "title": "reviewing the fix for other/elsewhere#99",
                            "status": "active",
                            "created_by_msg": "msg-001",
                        },
                        "messages": [
                            {
                                "msg_id": "msg-001",
                                "type": "propose",
                                "content": "naysayer review request — PR o/r#7",
                            }
                        ],
                    }
                }
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="o/r#7")
    assert ref.thread_id == "T-pr-review-r-7"
    assert mcp.args_for("chatroom_post_message")["thread_id"] == "T-pr-review-r-7"
    # Resolving found this PR's own thread, so there is nothing to open.
    assert all(name != "chatroom_open_thread" for name, _ in mcp.calls)


@pytest.mark.anyio
async def test_a_thread_whose_request_carries_no_ref_is_identified_by_its_title() -> None:
    """The mirror case, and the reason the title is read at all rather than dropped.

    Making the opener authoritative invites deleting the title as a source
    outright -- one source, no ordering, no fallback. It cannot be deleted: four
    live threads name their PR *only* in the title. All four
    (``T-pr-review-162/163/164/166`` in ``spirrow-voxelworld``) were opened by hand
    rather than by this gate, and their opening message says "PR #163" without the
    ``owner/repo`` qualification :func:`parse_pr_ref` requires -- shaped like the
    payload below.

    They sit on *legacy* ids, where being unidentifiable is not an error but a
    fall-through: the gate would decide the old thread is not this PR's, move to
    the qualified id and open a second ledger for a PR that already has one. That
    split is precisely what the legacy id exists to prevent, so a re-gate of one of
    those PRs has to land back on its existing thread.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-7": {
                        "thread": {
                            "title": "PR review (naysayer PR-gate) — o/r#7 (scoped re-gate)",
                            "status": "active",
                            "created_by_msg": "msg-001",
                        },
                        "messages": [
                            {
                                "msg_id": "msg-001",
                                "type": "propose",
                                "content": "# naysayer PR-gate — PR #7 @`0b2c565` = RC",
                            }
                        ],
                    }
                }
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="o/r#7")
    assert ref.thread_id == "T-pr-review-7"
    assert mcp.args_for("chatroom_post_message")["thread_id"] == "T-pr-review-7"
    assert all(name != "chatroom_open_thread" for name, _ in mcp.calls)


@pytest.mark.anyio
async def test_a_closing_note_naming_this_pr_does_not_make_the_thread_ours() -> None:
    """A resolved thread answers with its *closing* note, and closing notes name other PRs.

    Asking for ``mode="summary"`` and then reading whichever message came back
    first as "the opening request" is only the same thing while the thread is
    open: conclair filters a resolved thread down to its ``decide`` msgs, so the
    first (and only) message returned is the note that closed it -- and those say
    things like "superseded by owner/repo#9" as a matter of habit. When the PR
    named there is the one being gated, a stranger's thread reads back as this
    PR's own and the critique is posted into it. Nothing objects: conclair takes
    a ``report`` into a resolved thread (only ``decide`` is status-gated), so the
    ledger of a finished review quietly acquires an unrelated PR's verdict.

    The opener is fetched by the id the thread gives for it, so the summary's
    substitution cannot happen; blocking here is the whole point of the id check.
    """
    driver = _FakeDriver()
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-r-9": {
                        "thread": {
                            "title": "a review someone else already finished",
                            "status": "resolved",
                            "created_by_msg": "msg-001",
                        },
                        "messages": [
                            {
                                "msg_id": "msg-001",
                                "type": "propose",
                                "content": "naysayer review request — PR other/elsewhere#3",
                            },
                            {
                                "msg_id": "msg-002",
                                "type": "decide",
                                "content": "closing — superseded by o/r#9",
                            },
                        ],
                    }
                }
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with pytest.raises(ThreadIdCollisionError, match="other/elsewhere#3"):
        await _fire(orch, project="p", pr_ref="o/r#9")
    assert driver.reviewed == []
    assert all(name == "chatroom_get_thread" for name, _ in mcp.calls)


@pytest.mark.anyio
async def test_a_resolved_thread_is_still_identified_by_its_opening_request() -> None:
    """The other direction of the same substitution: a PR locked out of its own ledger.

    Same shape as the test above -- a resolved thread whose title carries no ref,
    so the messages have to answer -- but here the thread *is* this PR's and its
    closing note mentions a different one. Reading the summary's first message
    attributed the thread to that other PR, and the qualified id then refused the
    PR its own thread on every later gate, permanently and with a reason that was
    never true.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads(
                {
                    "T-pr-review-r-7": {
                        "thread": {
                            "title": "nightly gate",
                            "status": "resolved",
                            "created_by_msg": "msg-001",
                        },
                        "messages": [
                            {
                                "msg_id": "msg-001",
                                "type": "propose",
                                "content": "naysayer review request — PR o/r#7",
                            },
                            {
                                "msg_id": "msg-002",
                                "type": "decide",
                                "content": "closing — follow-up lives in other/elsewhere#3",
                            },
                        ],
                    }
                }
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    ref, _ = await _fire(orch, project="p", pr_ref="o/r#7")
    assert ref.thread_id == "T-pr-review-r-7"
    assert mcp.args_for("chatroom_post_message")["thread_id"] == "T-pr-review-r-7"
    # Resolving found the thread, so there is nothing to open (the re-review path).
    assert all(name != "chatroom_open_thread" for name, _ in mcp.calls)


# ---------- conclair reports failure in the payload, not by raising ---------- #


@pytest.mark.anyio
async def test_a_thread_that_is_not_there_is_absent_not_unidentifiable() -> None:
    """The regression, at the smallest scale it can be pinned.

    ``chatroom_get_thread`` on an id that does not exist answers with an error
    envelope inside a success response. Read as a thread payload it has no
    ``"thread"`` key, so the title and the opener are both empty, no PR parses out
    of either, and the answer is ``exists=True, pr=None`` -- "occupied by something
    unreadable", the one answer that blocks the qualified id.

    The envelope below is a verbatim copy of what the live server returned on
    2026-08-16, ``details`` included.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": lambda args: {
                "error_type": "ChatroomNotFoundError",
                "error": (
                    "Thread 'T-pr-review-spirrow-magickit-22' not found "
                    "in project 'spirrow-mindwire'"
                ),
                "details": {
                    "project": "spirrow-mindwire",
                    "thread_id": "T-pr-review-spirrow-magickit-22",
                },
            }
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    subject = await orch._thread_subject(
        project="spirrow-mindwire", thread_id="T-pr-review-spirrow-magickit-22"
    )
    assert subject.exists is False
    assert subject.pr is None


@pytest.mark.anyio
async def test_a_pr_with_no_ledger_thread_anywhere_still_gets_gated() -> None:
    """What the regression actually cost: no *new* PR could be reviewed at all.

    Nothing exists at the qualified id or the legacy one, which is the state of
    every PR the first time its gate fires. Reading "not there" as "there but
    unreadable" turned that into a hard refusal before the review ran, so the gate
    worked only for PRs that already had a ledger thread -- i.e. only for the ones
    it had already reviewed under the previous scheme. It first fired for real on
    ``SpirrowGames/spirrow-magickit#22``, whose thread had to be opened by hand
    before the Tier-B review could be run at all.
    """
    mcp = _FakeMcp()  # every chatroom_get_thread answers "not found"
    driver = _FakeDriver()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    ref, _ = await _fire(
        orch, project="spirrow-mindwire", pr_ref="SpirrowGames/spirrow-magickit#22"
    )
    assert ref.thread_id == "T-pr-review-spirrow-magickit-22"
    assert driver.reviewed == [PrRef("SpirrowGames", "spirrow-magickit", 22)]
    opened = mcp.args_for("chatroom_open_thread")
    assert opened["thread_id"] == "T-pr-review-spirrow-magickit-22"
    assert mcp.args_for("chatroom_post_message")["thread_id"] == ("T-pr-review-spirrow-magickit-22")


@pytest.mark.anyio
async def test_an_open_that_was_refused_is_not_treated_as_an_open() -> None:
    """A refused open must not be read as success just because it did not raise.

    Only "already exists" is idempotent. Any other refusal arrives the same way --
    an envelope in a success response -- so before it was recognised, *every*
    refusal was swallowed here, and the run went on to post a critique into a
    thread that had never been created.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_open_thread": _error_envelope(
                "ChatroomValidationError",
                "owner 'orchestrator' is not a registered identity in project 'p'",
                project="p",
            )
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    with pytest.raises(MagickitMcpError, match="ChatroomValidationError"):
        await _fire(orch, project="p", pr_ref="o/r#7")
    assert all(name != "chatroom_post_message" for name, _ in mcp.calls)


class _SubmittingDriver(_FakeDriver):
    """Posts the critique, then submits the GitHub review — the real driver's order.

    ``NaysayerPrReviewDriver.review`` awaits ``post_critique`` and *then*
    ``_submit_review``, deliberately: the human should see the critique even if the
    submission fails. That ordering is only safe while a failed post is loud.
    """

    def __init__(self) -> None:
        super().__init__()
        self.submitted = False

    async def review(
        self,
        pr: PrRef,
        *,
        post_critique: PostCritique,
        read_review_thread: Any = None,
    ) -> PrReviewOutcome:
        outcome = await super().review(
            pr, post_critique=post_critique, read_review_thread=read_review_thread
        )
        self.submitted = True
        return outcome


@pytest.mark.anyio
async def test_a_critique_that_never_reached_the_thread_stops_the_review() -> None:
    """A refused post must not be reported as a posted critique.

    ``chatroom_post_message`` into a thread that is not there answers with the same
    kind of envelope as the read (measured 2026-08-16). Read as success, the driver
    proceeded to submit the GitHub review -- leaving a verdict on the PR with no
    critique in any ledger, and a run that reported itself clean. The gate's whole
    value is that the reasoning is on the record next to the verdict.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads({"T-pr-review-r-7": _thread_payload("o/r#7")}),
            "chatroom_post_message": _error_envelope(
                "ChatroomNotFoundError",
                "Thread 'T-pr-review-r-7' not found in project 'p'",
                project="p",
                thread_id="T-pr-review-r-7",
            ),
        }
    )
    driver = _SubmittingDriver()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with pytest.raises(MagickitMcpError, match="ChatroomNotFoundError"):
        await _fire(orch, project="p", pr_ref="o/r#7")
    assert driver.submitted is False


@pytest.mark.anyio
async def test_fire_pr_review_non_exists_open_error_raises() -> None:
    # Only the "already exists" collision is idempotent — any other open error must propagate
    # (no masking; msg-459).
    mcp = _FakeMcp(
        raise_on={"chatroom_open_thread": MagickitMcpError("magickit MCP call failed: 500")}
    )
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    with pytest.raises(MagickitMcpError):
        await _fire(orch, project="p", pr_ref="o/r#7")
    assert all(name != "chatroom_post_message" for name, _ in mcp.calls)  # never posted


class _RaisingDriver:
    """A driver whose review fails before any critique (transient remote error)."""

    async def review(
        self,
        pr: PrRef,
        *,
        post_critique: PostCritique,
        read_review_thread: Any = None,
    ) -> PrReviewOutcome:
        _ = read_review_thread
        raise RuntimeError("transient github/lexora error")


@pytest.mark.anyio
async def test_fire_pr_review_does_not_leak_thread_on_review_error() -> None:
    # Tier B msg-453: the thread is opened lazily inside post_critique, so a review that raises
    # before producing a critique must NOT leave an abandoned empty T-pr-review-<n> behind.
    mcp = _FakeMcp()
    orch = PrReviewOrchestrator(mcp, driver=_RaisingDriver())  # type: ignore[arg-type]
    with pytest.raises(RuntimeError):
        await _fire(orch, project="p", pr_ref="o/r#1")
    assert all(name != "chatroom_open_thread" for name, _ in mcp.calls)
    assert all(name != "chatroom_post_message" for name, _ in mcp.calls)


@pytest.mark.anyio
async def test_fire_pr_review_opens_thread_then_posts_on_success() -> None:
    # On a successful review the thread is opened (with the request) and the critique posted —
    # open precedes post (lazy-open happens inside the single post_critique call).
    mcp = _FakeMcp()
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    await _fire(orch, project="p", pr_ref="o/r#1")
    # The leading reads are the thread-id resolution + the relay destination check; the writes
    # are what this pins. The second post is the design-thread relay — part of firing the gate
    # (D-1), not something a caller may or may not go on to do.
    names = [name for name, _ in mcp.calls if name != "chatroom_get_thread"]
    assert names == ["chatroom_open_thread", "chatroom_post_message", "chatroom_post_message"]


# --------------------------------------------------------------------------- #
# T-sweeper-posts-into-resolved-thread-blocks-r2-deploy W3 (Bohr msg-536):
# When the PR-gate's critique post is refused because the review thread got
# resolved (async race — a human merged and resolved before the review
# completed), the critique CANNOT land as a chatroom record but the GitHub
# PR review submitted by ``_submit_review`` is the primary artifact and
# still stands. The post_critique closure catches
# :class:`ThreadResolvedError` and returns normally so the driver continues.
#
# Contrast with ``test_a_critique_that_never_reached_the_thread_stops_the_review``:
# on ``ChatroomNotFoundError`` the review does NOT submit, because "the
# thread was never there" is a different fault whose safe answer is
# fail-closed. "The thread WAS there, was reasoned about, then got
# resolved" is a race, not a fault, and the verdict must still reach the
# PR page (the reader's primary surface).
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_w3_critique_post_thread_resolved_lets_driver_continue_to_submit() -> None:
    """``ThreadResolvedError`` on ``chatroom_post_message`` → driver continues.

    Unlike a not-found envelope (which stops the review), a resolved-thread
    envelope means the review thread WAS there and got resolved between
    review start and critique post. The GitHub PR review is the primary
    artifact the human reader sees on the PR page; the chatroom record is
    secondary. So the post refusal is caught inside ``post_critique`` and
    the driver continues to ``_submit_review``.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads({"T-pr-review-r-7": _thread_payload("o/r#7")}),
            "chatroom_post_message": _error_envelope(
                "ChatroomStateError",
                "Cannot post to thread 'T-pr-review-r-7' in status='resolved'",
                project="p",
                thread_id="T-pr-review-r-7",
            ),
        }
    )
    driver = _SubmittingDriver()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    ref, _outcome = await _fire(orch, project="p", pr_ref="o/r#7")
    assert driver.submitted is True, (
        "the driver must continue to _submit_review on ThreadResolvedError — "
        "the GitHub PR review is the primary artifact"
    )
    assert ref.thread_id == "T-pr-review-r-7"


@pytest.mark.anyio
async def test_w3_critique_post_thread_resolved_does_not_retry() -> None:
    """A single post attempt only; the type is non-retryable (msg-536 W5).

    ``ThreadResolvedError`` is terminal for this thread. A caller that
    retried on the same thread would 409 again — the exact loop the design
    exists to close. This test pins the "no retry within one review" side
    of that contract.
    """
    mcp = _FakeMcp(
        results={
            "chatroom_get_thread": _existing_threads({"T-pr-review-r-8": _thread_payload("o/r#8")}),
            "chatroom_post_message": _error_envelope(
                "ChatroomStateError",
                "Cannot post to thread 'T-pr-review-r-8' in status='resolved'",
                project="p",
                thread_id="T-pr-review-r-8",
            ),
        }
    )
    orch = PrReviewOrchestrator(mcp, driver=_SubmittingDriver())  # type: ignore[arg-type]
    await _fire(orch, project="p", pr_ref="o/r#8")
    # Scoped to the refusing thread: the relay goes to a different id, and counting both would
    # stop this pinning "no retry on THIS thread".
    ledger_posts = [
        args
        for name, args in mcp.calls
        if name == "chatroom_post_message" and args["thread_id"] == "T-pr-review-r-8"
    ]
    assert len(ledger_posts) == 1


# ---- D-6 (T-pr-gate-relay-belongs-to-the-conductor-not-the-gate) ---------- #


@pytest.mark.anyio
async def test_one_fire_lands_in_both_the_ledger_and_the_design_thread() -> None:
    # D-6 #1: the defect was a fire that reached the ledger and stopped there — ten hand-fired
    # gates out of ten on 2026-09-08, because the destination was the *caller's* state. Pins
    # both posts in order plus the relay's byte format.
    mcp = _FakeMcp()
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    _ref, _outcome, relay = await orch.fire_pr_review(
        project="p", pr_ref="o/r#7", design_thread=_DESIGN_THREAD, implementer="Heisenberg"
    )
    posts = [args for name, args in mcp.calls if name == "chatroom_post_message"]
    assert [args["thread_id"] for args in posts] == ["T-pr-review-r-7", _DESIGN_THREAD]
    ledger, design = posts
    assert ledger["author"] == "naysayer-pr-review"
    assert ledger["role"] == Role.NAYSAYER.value
    assert design["author"] == "pr-gate-relay"
    assert "role" not in design  # D-4: the relay holds no role (I-6)
    # APPROVE routes to the human even with an implementer on the roster: the relay is the
    # necessary condition for the verdict to ARRIVE, not for the Tier-C park to lift.
    # The heading is asserted through render_relay_heading, NOT a literal: the literal was
    # what let #244's original merge silently drop `@ sha` and starve verdict_heads on merge
    # with the admission wiring — a byte-identical failure to the head=None case
    # (T-pr-gate-relay-belongs-to-the-conductor msg-2835 §5 R-5(b)).
    assert design["content"] == (
        f"{render_relay_heading('o/r#7', 'sha1')}\n\n"
        "VERDICT: APPROVE (ci=success)\n\n"
        "LGTM\n\nVERDICT: APPROVE\n\n"
        # An APPROVE that stops at the human is a merge WAIT, not a Tier-C escalation (msg-4361):
        # the merge-wait line, no TIER-C line.
        f"{MERGE_WAIT_LINE}\n"
        "NEXT: human"
    )
    assert relay["route"] is RelayRoute.HUMAN
    assert relay["author"] == "pr-gate-relay"
    assert relay["content"] == design["content"]


@pytest.mark.anyio
async def test_a_relay_dropped_on_a_resolved_design_thread_returns_the_empty_msg_id_stub() -> None:
    # T-relay-drop-stub-pinned-only-against-the-fake (Bohr msg-2777 / msg-8407 / msg-8409 /
    # msg-8411): the empty ``msg_id`` that ``_post_design_relay`` returns when the design thread
    # is resolved is the ONLY observable that the verdict did not land there — the conductor
    # fails safe to the human on it and the driver exits 2 (D-5). Until this test, that value
    # was pinned only against the conductor's fake ``_ScriptedPrGate``, so production could
    # have returned a non-empty ``msg_id`` with the whole suite green.
    #
    # Targeted by ``thread_id``, not by tool name: only the design-thread post is refused, the
    # ledger post succeeds. The callable goes through ``_FakeMcp``, so the envelope is elevated
    # to ThreadResolvedError at ``raise_if_envelope`` — the same point production elevates it.
    ledger_thread = "T-pr-review-r-7"

    def _post(*, drop_relay: bool) -> Callable[[dict[str, Any]], dict[str, Any]]:
        def answer(arguments: dict[str, Any]) -> dict[str, Any]:
            thread_id = arguments["thread_id"]
            if drop_relay and thread_id == _DESIGN_THREAD:
                return _error_envelope(
                    "ChatroomStateError",
                    f"Cannot post to thread '{thread_id}' in status='resolved'",
                    project="p",
                    thread_id=thread_id,
                )
            return {"msg": {"msg_id": f"msg-for-{thread_id}"}}

        return answer

    async def fire(*, drop_relay: bool) -> tuple[_FakeMcp, _SubmittingDriver, dict[str, Any]]:
        mcp = _FakeMcp(results={"chatroom_post_message": _post(drop_relay=drop_relay)})
        driver = _SubmittingDriver()
        orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
        _ref, _outcome, relay = await orch.fire_pr_review(
            project="p", pr_ref="o/r#7", design_thread=_DESIGN_THREAD, implementer="Heisenberg"
        )
        return mcp, driver, relay

    _mcp_ok, _driver_ok, relay_ok = await fire(drop_relay=False)
    mcp, driver, relay_dropped = await fire(drop_relay=True)

    # 1. Premise: the landed relay carries a real msg_id, else the equality in 3. means nothing.
    assert relay_ok["msg_id"] != ""

    # 2. Absolute contract (Obj-2-1): the keys downstream reads exist on BOTH paths, so a change
    #    that drops one from the success and the stub together cannot hide behind 3.
    for relay in (relay_ok, relay_dropped):
        assert {"msg_id", "author", "content", "route"} <= set(relay)
        assert relay["author"] == RELAY_AUTHOR
        assert relay["content"]

    # 3. Relative contract (Obj-1-1): the stub is the landed relay with msg_id emptied — every
    #    other key, including any added to the success path later, must match.
    assert relay_dropped == {**relay_ok, "msg_id": ""}

    # Disposition (1): the drop did not roll back the ledger post, and the GitHub review — the
    # primary artifact — was still submitted.
    posts = [args["thread_id"] for name, args in mcp.calls if name == "chatroom_post_message"]
    assert posts == [ledger_thread, _DESIGN_THREAD]
    assert driver.submitted is True


@pytest.mark.anyio
async def test_verdict_heads_reads_the_head_out_of_the_production_relay_body() -> None:
    # T-pr-gate-relay-belongs-to-the-conductor msg-2835 §5 R-5(c): the ROUND TRIP over
    # production. render_relay_heading → chatroom body → verdict_heads → the same head. This is
    # the one pin whose failure catches "production drops the renderer" (§3): a test that just
    # asserts .startswith(render_relay_heading(...)) is byte-happy with a 4-char SHA that
    # verdict_heads then silently drops, and the R6 admission check goes structurally dead. So
    # the fixture uses a 7-hex-char head — the minimum ``_RELAY_HEAD_RE`` requires — and asserts
    # that verdict_heads recovers exactly that head from the body the orchestrator wrote.
    head = "0123abc"  # 7 hex chars — the minimum verdict_heads' _RELAY_HEAD_RE accepts.
    outcome = PrReviewOutcome(
        verdict=ReviewEvent.APPROVE,
        body="LGTM\n\nVERDICT: APPROVE",
        ci_state=CiState.SUCCESS,
        head_sha=head,
    )
    mcp = _FakeMcp()
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver(outcome))  # type: ignore[arg-type]
    _ref, _outcome, relay = await orch.fire_pr_review(
        project="p", pr_ref="o/r#7", design_thread=_DESIGN_THREAD, implementer="Heisenberg"
    )
    # Round-trip against the WRITTEN body (what a reader would see on chatroom_get_thread), not
    # against a locally re-rendered heading: if production ever stopped calling
    # render_relay_heading (§3), the frozenset would go empty and this assertion would flip.
    assert verdict_heads([relay["content"]]) == frozenset({head})


@pytest.mark.anyio
async def test_design_thread_that_is_a_ledger_id_raises_before_the_paid_review() -> None:
    # D-6 #2: the ledger id is the one wrong value the operator has to hand — naysayer_review.py
    # prints it and nothing else — so without this check the easiest answer is a silent no-op
    # reported as success. The exception alone is not enough: it must be raised before the Gemini
    # judgement is paid for, so what is pinned is that the driver's ``review`` was never awaited.
    mcp = _FakeMcp()
    driver = _FakeDriver()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="LEDGER id grammar"):
        await orch.fire_pr_review(
            project="p",
            pr_ref="o/r#7",
            design_thread="T-pr-review-spirrow-mindwire-236",
            implementer=None,
        )
    assert driver.reviewed == []  # nothing was judged, so nothing was billed
    assert all(name != "chatroom_post_message" for name, _ in mcp.calls)


@pytest.mark.anyio
async def test_design_thread_may_start_with_the_ledger_prefix() -> None:
    # D-6 #3: the ledger check is a grammar, not startswith(prefix).
    # T-pr-review-threads-outlive-their-prs is a live design thread in the sweep list; a prefix
    # test would refuse it and re-open this very defect on the thread most likely to discuss it.
    mcp = _FakeMcp()
    orch = PrReviewOrchestrator(mcp, driver=_FakeDriver())  # type: ignore[arg-type]
    live = "T-pr-review-threads-outlive-their-prs"
    await _fire(orch, project="p", pr_ref="o/r#7", design_thread=live)
    relayed = [args for name, args in mcp.calls if name == "chatroom_post_message"][-1]
    assert relayed["thread_id"] == "T-pr-review-threads-outlive-their-prs"


@pytest.mark.anyio
async def test_design_thread_must_exist() -> None:
    # D-2(c): a destination that is not there fails before the review is paid for, not after.
    mcp = _FakeMcp()
    driver = _FakeDriver()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="does not exist"):
        await orch.fire_pr_review(
            project="p", pr_ref="o/r#7", design_thread="T-not-a-thread", implementer=None
        )
    assert driver.reviewed == []


# ---------- L2 merge gate: require_ci_success (ADR-2026-06-03-16 D-3) ------ #


class _FakeGitHubCi:
    """Minimal GitHubReviewClient stub returning a fixed CI status."""

    async def list_issue_comments(self, pr: Any) -> list[Any]:
        return []

    async def post_issue_comment(self, pr: Any, body: str) -> None:
        raise NotImplementedError

    async def fetch_compare_facts(self, owner: str, repo: str, base_ref: str, head_sha: str) -> Any:
        raise NotImplementedError

    async def list_issue_bodies(
        self, owner: str, repo: str, *, creator: str
    ) -> list[tuple[int, str]]:
        return []

    async def create_issue(
        self, owner: str, repo: str, *, title: str, body: str, labels: tuple[str, ...] = ()
    ) -> int:
        raise NotImplementedError

    async def fetch_compare_status(
        self, owner: str, repo: str, base_sha: str, head_sha: str
    ) -> str:
        return "ahead"

    def __init__(self, ci: CiStatus) -> None:
        self._ci = ci

    async def fetch_pr_diff(self, pr: PrRef) -> str:
        raise NotImplementedError

    async def fetch_pr_base_and_head(self, pr: PrRef) -> tuple[str, str]:
        raise NotImplementedError

    async def fetch_compare_diff(self, owner: str, repo: str, base_ref: str, head_sha: str) -> str:
        raise NotImplementedError

    async def fetch_ci_status(self, pr: PrRef) -> CiStatus:
        return self._ci

    async def fetch_pr_reviews(self, pr: PrRef) -> list[ReviewInfo]:
        return []

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        return []

    async def find_cross_pr_head_bound_approves(self, pr: PrRef, *, reviewer_login: str) -> Any:
        # Orchestrator L2 tests never exercise B-(a); return empty (the fail-open baseline).
        # Kept for GitHubReviewClient Protocol compliance.
        from spirrow_mindwire.github.client import CoverageLookup

        return CoverageLookup()

    async def submit_review(
        self, pr: PrRef, *, event: ReviewEvent, body: str, commit_id: str | None = None
    ) -> dict[str, Any]:
        raise NotImplementedError

    async def probe_identity(self) -> int:
        # Orchestrator L2 tests never exercise the naysayer classification funnel; return
        # 200 so any accidental call yields a well-defined value. Kept for
        # GitHubReviewClient Protocol compliance (T-gate-review-submit-failure-handling PR-A).
        return 200

    async def fetch_pr_state(self, pr: Any) -> Any:
        from spirrow_mindwire.github.client import PrResolution, PrState

        return PrState(ref=pr, resolution=PrResolution.OPEN, body=getattr(self, "pr_body", ""))

    async def fetch_pr_files(self, pr: PrRef) -> Any:
        # ADR-14 §7.3 Protocol compliance (never reached: routing facts already raise).
        raise NotImplementedError

    async def fetch_pr_routing_facts(self, pr: PrRef) -> Any:
        # ADR-14 §7.3 Protocol compliance. Raising reads as "could not read the PR's labels",
        # which the driver routes fail-safe to the Gemini tier.
        raise NotImplementedError

    async def fetch_file_at(self, pr: PrRef, *, path: str, ref: str) -> str | None:
        # Orchestrator L2 tests never read a file at a ref. Kept for GitHubReviewClient
        # Protocol compliance.
        raise NotImplementedError

    async def aclose(self) -> None:
        return None


@pytest.mark.anyio
async def test_require_ci_success_returns_status_when_green() -> None:
    gh = _FakeGitHubCi(CiStatus(CiState.SUCCESS, "sha1", []))
    status = await require_ci_success(gh, PrRef("o", "r", 1))
    assert status.state is CiState.SUCCESS


@pytest.mark.anyio
@pytest.mark.parametrize(
    "ci",
    [
        CiStatus(CiState.FAILURE, "sha1", ["test"]),
        CiStatus(CiState.PENDING, "sha1", []),
        CiStatus(CiState.UNKNOWN, None, []),
    ],
)
async def test_require_ci_success_blocks_when_not_green(ci: CiStatus) -> None:
    # L2 is the deterministic merge gate — it must block on anything but SUCCESS, independently of
    # any naysayer APPROVE (fail-closed).
    gh = _FakeGitHubCi(ci)
    with pytest.raises(MergeBlockedError):
        await require_ci_success(gh, PrRef("o", "r", 1))


# ---------- ChatroomWatcher.add_watch (standing role watches) ------------- #


class _FakeDispatcher:
    def __init__(self) -> None:
        self.spawned: list[tuple[ThreadRef, Role]] = []
        self.dispatched: list[Any] = []

    async def spawn_instance(
        self, thread_ref: ThreadRef, role: Role, instance_id: str
    ) -> SessionHandle:
        self.spawned.append((thread_ref, role))
        return SessionHandle(
            session_id=new_ulid(),
            instance_id=instance_id,
            adapter_id="fake",
            thread_ref=thread_ref,
            role=role,
            started_at=_TS,
        )

    async def dispatch(self, handle: SessionHandle, event: Any) -> None:
        self.dispatched.append(event)

    async def halt(self, handle: SessionHandle) -> None:
        return None


class _StubMcp:
    def __init__(self, messages: list[dict[str, Any]] | None = None) -> None:
        self._messages = messages or []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        return {"messages": self._messages}


@pytest.mark.anyio
async def test_add_watch_spawns_and_registers_for_polling() -> None:
    dispatcher = _FakeDispatcher()
    watcher = ChatroomWatcher(_StubMcp(), dispatcher, watches=[])  # type: ignore[arg-type]
    ref = ThreadRef(project_id="p", thread_id="T-x-1", chatroom_uri="mc://t")
    spec = WatchSpec(thread_ref=ref, role=Role.PROPOSER)
    await watcher.add_watch(spec, baseline=False)
    assert dispatcher.spawned == [(ref, Role.PROPOSER)]
    # C1 regression guard: the watch must be registered for polling, not only spawned —
    # otherwise poll_once() (which iterates _watches) never polls it.
    assert spec in watcher._watches
    # idempotent: adding the same watch again does not spawn or register twice.
    await watcher.add_watch(spec, baseline=False)
    assert len(dispatcher.spawned) == 1
    assert watcher._watches.count(spec) == 1


@pytest.mark.anyio
async def test_add_watch_then_poll_dispatches() -> None:
    dispatcher = _FakeDispatcher()
    mcp = _StubMcp([{"msg_id": "m1", "author": "proposer", "content": "hello", "timestamp": ""}])
    watcher = ChatroomWatcher(mcp, dispatcher, watches=[])  # type: ignore[arg-type]
    ref = ThreadRef(project_id="p", thread_id="T-x-1", chatroom_uri="mc://t")
    await watcher.add_watch(WatchSpec(thread_ref=ref, role=Role.PROPOSER), baseline=False)
    dispatched = await watcher.poll_once()
    assert dispatched == 1
    assert len(dispatcher.dispatched) == 1


# --- T-pr-event-advances-thread R2 / R11: the ci-hold marker on the production relay body ---- #


async def _relay_for(ci_state: CiState, *, ci_gated: bool) -> str:
    outcome = PrReviewOutcome(
        verdict=ReviewEvent.COMMENT if ci_gated else ReviewEvent.APPROVE,
        body="CI is still running\n\nVERDICT: COMMENT",
        ci_state=ci_state,
        head_sha="0123abcdef",
        ci_gated=ci_gated,
    )
    orch = PrReviewOrchestrator(_FakeMcp(), driver=_FakeDriver(outcome))  # type: ignore[arg-type]
    _ref, _outcome, relay = await orch.fire_pr_review(
        project="p", pr_ref="o/r#7", design_thread=_DESIGN_THREAD, implementer="Heisenberg"
    )
    return str(relay["content"])


@pytest.mark.anyio
async def test_a_ci_pending_hold_relay_carries_the_ci_hold_marker_round_trip() -> None:
    # R2 round trip over the production writer: the body the orchestrator posts names the held
    # head, ci_hold_head reads it back, and verdict_heads does NOT count it (R11) — a hold is
    # not a review, so R6 must not refuse 1b's single re-fire on that head.
    from spirrow_mindwire.conductor.gate_records import ci_hold_head

    body = await _relay_for(CiState.PENDING, ci_gated=True)
    assert ci_hold_head(body) == "0123abcdef"
    assert verdict_heads([body]) == frozenset()


@pytest.mark.anyio
@pytest.mark.parametrize("state", [CiState.UNKNOWN, CiState.FAILURE])
async def test_unknown_and_failure_holds_carry_no_ci_hold_marker(state: CiState) -> None:
    # R2: re-firing on UNKNOWN (token / permission fault) or FAILURE reproduces the same answer,
    # so neither is marked, and their heading keeps counting for R6 as before.
    from spirrow_mindwire.conductor.gate_records import ci_hold_head

    body = await _relay_for(state, ci_gated=True)
    assert ci_hold_head(body) is None
    assert verdict_heads([body]) == frozenset({"0123abcdef"})


@pytest.mark.anyio
async def test_a_real_verdict_relay_carries_no_ci_hold_marker() -> None:
    from spirrow_mindwire.conductor.gate_records import ci_hold_head

    body = await _relay_for(CiState.SUCCESS, ci_gated=False)
    assert ci_hold_head(body) is None


# ---------- A-1 preflight: the design thread's head must not hand to a persona ---------- #
# T-gate-firing-ignores-loop-state-and-prior-verdicts T3 (msg-1623 §1/§2, go msg-1624).


class _HeadMcp(_FakeMcp):
    """``_FakeMcp`` whose design thread carries one message: ``head``.

    ``read_fails`` makes the second read of the design thread -- the preflight's; the first is
    the existence check (:meth:`_validate_design_thread`) -- raise a transport failure.
    """

    def __init__(self, head: str | None, *, read_fails: bool = False) -> None:
        super().__init__()
        self._head = head
        self._read_fails = read_fails

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "chatroom_get_thread" and arguments["thread_id"] == _DESIGN_THREAD:
            self.calls.append((name, arguments))
            reads = sum(1 for n, a in self.calls if n == name and a["thread_id"] == _DESIGN_THREAD)
            if self._read_fails and reads == 2:
                raise MagickitMcpError("transport down")
            messages = [] if self._head is None else [{"author": "Bohr", "content": self._head}]
            return {"thread": {"title": "design"}, "messages": messages}
        return await super().call_tool(name, arguments)


_A1_LOGGER = "spirrow_mindwire.orchestrator"


@pytest.mark.anyio
@pytest.mark.parametrize(
    "head",
    [
        "done\n\nNEXT: pr-review o/r#7",
        "decide this\n\nTIER-C: cost\nNEXT: human",
        "finished\n\nSTOP: done",
        # Obj-1-1 regression: the wake names a persona, yet the parked head must pass, because
        # the accepted terminal form is read before the NEXT token.
        "waiting\n\nBLOCKED-ON: queue-empty spirrow-mindwire\nNEXT: Bohr",
        "legacy\n\nNEXT: none",
    ],
    ids=["pr-review", "human", "stop-done", "blocked-on-wake", "legacy-none"],
)
async def test_a1_preflight_lets_a_ready_head_fire(head: str) -> None:
    driver = _FakeDriver()
    orch = PrReviewOrchestrator(_HeadMcp(head), driver=driver)  # type: ignore[arg-type]
    await _fire(orch, project="p", pr_ref="o/r#7")
    assert len(driver.reviewed) == 1


@pytest.mark.anyio
async def test_a1_preflight_refuses_a_persona_head_before_the_paid_review(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # R-A-1 (msg-456): conclair #21 was fired while its head still read NEXT: <implementer>.
    mcp = _HeadMcp("4 items back to you\n\nNEXT: Heisenberg")
    driver = _FakeDriver()
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with (
        caplog.at_level("WARNING", logger=_A1_LOGGER),
        pytest.raises(ValueError, match="role persona"),
    ):
        await _fire(orch, project="p", pr_ref="o/r#7")
    assert driver.reviewed == []  # nothing judged, nothing billed
    assert all(
        name not in ("chatroom_open_thread", "chatroom_post_message") for name, _ in mcp.calls
    )
    refused = [r.getMessage() for r in caplog.records if "REFUSED" in r.getMessage()]
    assert len(refused) == 1
    assert _DESIGN_THREAD in refused[0] and "o/r#7" in refused[0] and "Heisenberg" in refused[0]


@pytest.mark.anyio
async def test_a1_preflight_fails_open_when_the_thread_cannot_be_read(
    caplog: pytest.LogCaptureFixture,
) -> None:
    driver = _FakeDriver()
    mcp = _HeadMcp("NEXT: Heisenberg", read_fails=True)
    orch = PrReviewOrchestrator(mcp, driver=driver)  # type: ignore[arg-type]
    with caplog.at_level("WARNING", logger=_A1_LOGGER):
        await _fire(orch, project="p", pr_ref="o/r#7")
    assert len(driver.reviewed) == 1
    assert any(
        "A-1 preflight" in r.getMessage() and "could not read" in r.getMessage()
        for r in caplog.records
    )


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("head", "reason"),
    [
        (None, "no readable latest message"),
        ("a reply with no control line at all", "no NEXT token"),
        # A broken terminal form: its NEXT token (a persona here) must not be read.
        ("bad\n\nSTOP: finished\nNEXT: Heisenberg", "refused terminal form"),
        # The retired NEXT: operator token is not a persona, so it must not be refused as one
        # (PR #569 gate objection: the documented operator fail-open had no test).
        ("hand work\n\nNEXT: operator", "retired NEXT: operator"),
    ],
    ids=["no-message", "no-control-line", "refused-terminal-form", "retired-operator"],
)
async def test_a1_preflight_fails_open_when_the_head_cannot_be_interpreted(
    head: str | None, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    driver = _FakeDriver()
    orch = PrReviewOrchestrator(_HeadMcp(head), driver=driver)  # type: ignore[arg-type]
    with caplog.at_level("WARNING", logger=_A1_LOGGER):
        await _fire(orch, project="p", pr_ref="o/r#7")
    assert len(driver.reviewed) == 1
    assert any(
        "A-1 preflight" in r.getMessage() and reason in r.getMessage() for r in caplog.records
    )
