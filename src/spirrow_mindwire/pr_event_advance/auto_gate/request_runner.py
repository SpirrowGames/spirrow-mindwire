"""The I/O half of the review-request trigger (T-gate-fires-on-review-request v1.1 §A / v1.2 §B).

Run by :func:`.runner.run_pass` before 1c's own loop (v1 §5: a person is waiting), sharing 1c's
daily counter and per-tick slots (D7). The per-PR order is v1.1 §A with v1.1 §B's swap (the
timeline is read before the project is resolved):

1. the timeline -> the newest request naming the review login (failure: notice, v1.2 §B);
2. the PR's own project (unresolved: wait an hour from the request, then notice);
3. M1 / M2 -> notice;
4. the receiving thread ``T-gate-request-<repo>-<n>``: unreadable -> notice
   ``receiving-thread-unreadable`` (the read error in ``detail`` only); a marker for this
   request -> noop; resolved -> notice ``receiving-thread-closed``;
5. M6: the day's cap -> notice ``cap``. A tick whose slots ran out waits silently: the next tick
   (minutes later) takes it, and a "daily cap" notice would be false (D6: a wait is not noticed);
6. M7: the thread's tail is someone else's turn -> wait; when that turn is ``human`` (the tail's
   last ``NEXT:`` line or its ``next_participant`` field) -> notice ``receiving-thread-stopped``;
7. fire: open the thread with the fire post as its ``propose_content``, or post into it. An
   "already exists" on open re-reads once and goes back to 4; any other open failure is
   noticed once as ``open-failed`` and retried next tick (msg-10373 §3).

Chatroom producer surface (OBL-CHATROOM-PRODUCER-READER-SURFACE)
----------------------------------------------------------------

Intended reader of the fire post: the conductor, through its final ``NEXT: pr-review`` line.
A receiving thread found resolved is never written: step 4 answers it with the PR comment
``receiving-thread-closed``, which reaches the member who asked. A thread resolved between the
read and the write raises :class:`ThreadResolvedError`; it is caught and the disposition is
**(1)**: the refusal goes into this tick's JSON (the sweep's durable tick log), and the next
tick reads the thread again and notices it on the PR.

PR comments (D6) are the member-facing surface. One that cannot be written is recorded as
``notice-undeliverable`` in the tick JSON and summed into the digest line (v1.1 §B).
"""

from __future__ import annotations

import logging
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from ...chatroom.status import is_terminal_status
from ...conductor.handoff import HUMAN_TOKEN, parse_next_token, posted_at_of
from ...gate_bootstrap import DEFAULT_SWEEPER_OWNER
from ...github.client import (
    GatePr,
    GateRequestReadError,
    GitHubHTTPError,
    IssueCommentInfo,
    PrRef,
    ReviewInfo,
    ReviewRequestEvent,
)
from ...magickit.client import MagickitMcpError, McpToolCaller, ThreadResolvedError
from ...repo_projects import INCOMPLETE, PrProject
from ...value_objects import Role
from ..decide import PR_EVENT_RELAY_AUTHOR, Post, thread_refs
from .decide import tail_decision
from .request import (
    REQUEST_ALREADY_FIRED,
    RequestNotice,
    latest_request,
    notice_already_posted,
    notice_window_start,
    project_wait_expired,
    receiving_thread_id,
    render_notice,
    request_already_fired,
    request_post,
    request_prefilter,
    requests_gate,
    timeline_failure_reason,
)

logger = logging.getLogger(__name__)

#: The registered identity a receiving thread is opened under (msg-10373). The one the other
#: mechanical thread openers use (``orchestrator._DEFAULT_OWNER``, ``gate_bootstrap``):
#: ``pr-event-relay`` is a post author only, never a registered owner. The fire post's author
#: stays ``pr-event-relay`` in the posts that follow; the opening post (``propose_content``) was
#: observed recorded under this owner instead (spirrow-lexora msg-1246, 2026-12-06), which is
#: observed behaviour, not a Magickit contract. M4 does not depend on it: it reads the opening
#: post whatever its author (``trust_opener``; tests/test_auto_gate.py::
#: test_request_opens_the_receiving_thread_and_fires_once_per_event).
RECEIVING_OWNER = DEFAULT_SWEEPER_OWNER
#: The thread tags a receiving thread is opened with. None of them is a sweep-exclude tag.
RECEIVING_TAGS: tuple[str, ...] = ("gate-request", "naysayer")
#: A request waiting for the next tick's slots, or behind someone else's turn (no notice).
WAIT_TICK_SLOTS = "tick-slots"
WAIT_QUEUED_BEHIND = "queued-behind"
WAIT_PROJECT = "pr-project-incomplete-waiting"


class RequestSource(Protocol):
    """The GitHub calls the review-request pass makes (:class:`~...github.client.GitHubClient`)."""

    async def fetch_review_request_events(self, pr: PrRef) -> list[ReviewRequestEvent]: ...

    async def list_issue_comments(self, pr: PrRef) -> list[IssueCommentInfo]: ...

    async def post_issue_comment(self, pr: PrRef, body: str) -> None: ...

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]: ...


class FireBudget(Protocol):
    """1c's counter and slots, shared (D7). Implemented by :class:`.runner._Budget`."""

    def daily_exhausted(self) -> bool: ...

    def tick_exhausted(self) -> bool: ...

    def spend(self, ref: str) -> None: ...


@dataclass
class RequestPassResult:
    """What the pass did, merged into the tick's :class:`.runner.PassReport` by the caller."""

    #: Every PR carrying the request signal: 1c's loop skips them as ``review-requested``.
    signalled: set[str] = field(default_factory=set)
    examined: int = 0
    posted: list[dict[str, Any]] = field(default_factory=list)
    notices: list[dict[str, Any]] = field(default_factory=list)
    failures: list[dict[str, Any]] = field(default_factory=list)
    noops: dict[str, list[str]] = field(default_factory=dict)
    waits: dict[str, list[str]] = field(default_factory=dict)
    decisions: list[dict[str, Any]] = field(default_factory=list)
    #: PR refs whose notice could not be written (v1.1 §B): the digest line counts them.
    undeliverable: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class RequestTarget:
    """One listed PR with its repo's project resolution."""

    pr: GatePr
    pr_project: PrProject


@dataclass
class _Ctx:
    mcp: McpToolCaller
    gh: RequestSource
    budget: FireBudget
    review_login: str
    now: datetime
    live: bool
    roster: Mapping[str, Role] | None
    result: RequestPassResult


async def run_request_pass(
    *,
    mcp: McpToolCaller,
    gh: RequestSource,
    targets: Sequence[RequestTarget],
    budget: FireBudget,
    review_login: str,
    now: datetime,
    live: bool,
    roster: Mapping[str, Role] | None,
) -> RequestPassResult:
    """Judge (and in live mode act on) every PR whose reviewers name ``review_login``."""
    result = RequestPassResult()
    ctx = _Ctx(mcp, gh, budget, review_login, now, live, roster, result)
    for target in targets:
        if not requests_gate(target.pr, review_login):
            continue
        result.signalled.add(target.pr.ref.slug)
        result.examined += 1
        try:
            await _handle(ctx, target)
        except Exception as exc:  # isolation boundary: one PR's fault costs that PR only
            logger.warning("gate-request: %s failed: %r", target.pr.ref.slug, exc)
            _skip(ctx, target.pr, f"error: {exc!r}")
    return result


def _decision(ctx: _Ctx, pr: GatePr, result: str, reason: str | None = None) -> None:
    if not ctx.live:
        row = {"pr_ref": pr.ref.slug, "trigger": "review-request", "result": result}
        if reason is not None:
            row["reason"] = reason
        ctx.result.decisions.append(row)


def _skip(ctx: _Ctx, pr: GatePr, why: str) -> None:
    ctx.result.failures.append({"pr_ref": pr.ref.slug, "trigger": "review-request", "reason": why})
    _decision(ctx, pr, "skipped", why)


def _wait(ctx: _Ctx, pr: GatePr, why: str) -> None:
    ctx.result.waits.setdefault(why, []).append(pr.ref.slug)
    _decision(ctx, pr, "wait", why)


async def _handle(ctx: _Ctx, target: RequestTarget) -> None:
    pr = target.pr
    try:
        events = await ctx.gh.fetch_review_request_events(pr.ref)
    except GateRequestReadError as exc:
        reason = timeline_failure_reason(transient=exc.transient, code=exc.code)
        await _notice(ctx, pr, None, reason, detail=str(exc))
        return
    event = latest_request(events, ctx.review_login)
    if event is None:
        await _notice(ctx, pr, None, RequestNotice.REQUEST_EVENT_MISSING.value)
        return
    project = target.pr_project.project
    if project is None:
        if target.pr_project.reason == INCOMPLETE:
            if not project_wait_expired(event, ctx.now):
                _wait(ctx, pr, WAIT_PROJECT)
                return
            reason = RequestNotice.PR_PROJECT_INCOMPLETE.value
        else:
            reason = RequestNotice.PR_PROJECT_AMBIGUOUS.value
        await _notice(ctx, pr, event.event_id, reason, detail=target.pr_project.describe())
        return
    refused = request_prefilter(pr, event, ctx.review_login)
    if refused is not None:
        await _notice(ctx, pr, event.event_id, refused.value)
        return
    thread_id = receiving_thread_id(pr.ref)
    for attempt in range(2):
        outcome = await _judge_and_fire(ctx, pr, event, project, thread_id)
        if outcome != "exists" or attempt == 1:
            if outcome == "exists":
                _skip(ctx, pr, "thread-open-raced: still not readable as this PR's")
            return


async def _read_thread(
    ctx: _Ctx, project: str, thread_id: str
) -> tuple[list[dict[str, Any]] | None, str | None, str | None]:
    """``(messages, status, None)``; ``(None, None, None)`` when absent; ``(.., .., why)``."""
    try:
        result = await ctx.mcp.call_tool(
            "chatroom_get_thread", {"project": project, "thread_id": thread_id, "mode": "full"}
        )
    except MagickitMcpError as exc:
        if "not found" in str(exc).lower():
            return None, None, None
        return None, None, f"thread-unreadable: {exc}"
    raw = result.get("messages") if isinstance(result, dict) else None
    messages = [m for m in raw if isinstance(m, dict)] if isinstance(raw, list) else []
    meta = result.get("thread") if isinstance(result, dict) else None
    status = meta.get("status") if isinstance(meta, dict) else None
    return messages, status if isinstance(status, str) else None, None


async def _judge_and_fire(
    ctx: _Ctx, pr: GatePr, event: ReviewRequestEvent, project: str, thread_id: str
) -> str:
    """Steps 4-7 once. ``"exists"`` asks the caller to re-read after an open race."""
    messages, status, why = await _read_thread(ctx, project, thread_id)
    if why is not None:
        _skip(ctx, pr, why)
        # SC-5 (msg-14768): told on the PR once per (event, reason), like the timeline failure;
        # the read error stays in ``detail`` (tick JSON) and never reaches the comment or marker
        # (tests/test_auto_gate.py::test_unreadable_receiving_thread_is_noticed_once_then_fires).
        await _notice(
            ctx, pr, event.event_id, RequestNotice.RECEIVING_THREAD_UNREADABLE.value, detail=why
        )
        return "done"
    repo = f"{pr.ref.owner}/{pr.ref.repo}"
    number = pr.ref.number
    if messages is not None and request_already_fired(
        messages, repo=repo, number=number, event=event.event_id, trust_opener=True
    ):
        ctx.result.noops.setdefault(REQUEST_ALREADY_FIRED, []).append(pr.ref.slug)
        _decision(ctx, pr, "noop", REQUEST_ALREADY_FIRED)
        return "done"
    if messages is not None and status is not None and is_terminal_status(status):
        await _notice(ctx, pr, event.event_id, RequestNotice.RECEIVING_THREAD_CLOSED.value)
        return "done"
    if ctx.budget.daily_exhausted():
        await _notice(ctx, pr, event.event_id, RequestNotice.CAP.value)
        return "done"
    if ctx.live and ctx.budget.tick_exhausted():
        _wait(ctx, pr, WAIT_TICK_SLOTS)
        return "done"
    if messages:
        tail = messages[-1]
        raw_np = tail.get("next_participant")
        decided = tail_decision(
            str(tail.get("content", "")),
            repo=repo,
            number=number,
            roster=ctx.roster,
            next_participant=raw_np if isinstance(raw_np, str) and raw_np else None,
            posted_at=posted_at_of(tail),
        )
        if not isinstance(decided, Post):
            if _waits_on_human(tail):
                # No AI acts in a receiving thread: a tail parked on a person would hold the
                # request silently (D6). Told once per (event, reason); not marked fired, so the
                # tick after the tail is cleared fires it (tests/test_auto_gate.py::
                # test_request_behind_a_human_tail_is_noticed_once_then_fires).
                await _notice(ctx, pr, event.event_id, RequestNotice.RECEIVING_THREAD_STOPPED.value)
                return "done"
            _wait(ctx, pr, WAIT_QUEUED_BEHIND)
            return "done"
    refs = tuple(
        f"{r.project}/{r.thread_id}" if r.project else r.thread_id
        for r in thread_refs(pr.body).thread_lines
    )
    post = request_post(repo=repo, number=number, event=event, thread_refs=refs)
    if not ctx.live:
        _decision(ctx, pr, "would-fire", thread_id)
        return "done"
    if messages is None:
        opened = await _open(ctx, pr, event, project, thread_id, post)
        if opened != "ok":
            return opened
        msg_id = ""
    else:
        msg_id_or_none, failure = await _post(ctx, project, thread_id, post)
        if failure is not None:
            _skip(ctx, pr, failure)
            return "done"
        msg_id = msg_id_or_none or ""
    ctx.budget.spend(pr.ref.slug)
    ctx.result.posted.append(
        {
            "pr_ref": pr.ref.slug,
            "trigger": "review-request",
            "thread_id": thread_id,
            "event": event.event_id,
            "msg_id": msg_id,
        }
    )
    return "done"


def _waits_on_human(tail: Mapping[str, Any]) -> bool:
    """The tail hands to ``human``, by its last ``NEXT:`` line or its ``next_participant`` field.

    Either one suffices: when they disagree the thread leans to the side a person must look at.
    """
    raw_np = tail.get("next_participant")
    if isinstance(raw_np, str) and raw_np.strip().casefold() == HUMAN_TOKEN:
        return True
    token = parse_next_token(str(tail.get("content", "")))
    return token is not None and token.casefold() == HUMAN_TOKEN


async def _open(
    ctx: _Ctx, pr: GatePr, event: ReviewRequestEvent, project: str, thread_id: str, post: Post
) -> str:
    """Open the receiving thread. A failure is noticed once per request and retried (D6)."""
    try:
        await ctx.mcp.call_tool(
            "chatroom_open_thread",
            {
                "project": project,
                "thread_id": thread_id,
                "title": f"gate request: {pr.ref.slug}",
                "owner": RECEIVING_OWNER,
                "propose_content": post.render(),
                "tags": list(RECEIVING_TAGS),
            },
        )
    except MagickitMcpError as exc:
        if "already exists" in str(exc).lower():
            return "exists"  # opened by someone else meanwhile: re-read (v1.1 §A step 7)
        _skip(ctx, pr, f"open-failed: {exc}")
        # D6: not silent. One PR comment per (event, open-failed); the next tick retries.
        await _notice(ctx, pr, event.event_id, RequestNotice.OPEN_FAILED.value, detail=str(exc))
        return "done"
    return "ok"


async def _post(
    ctx: _Ctx, project: str, thread_id: str, post: Post
) -> tuple[str | None, str | None]:
    try:
        result = await ctx.mcp.call_tool(
            "chatroom_post_message",
            {
                "project": project,
                "thread_id": thread_id,
                "msg_type": "report",
                "author": PR_EVENT_RELAY_AUTHOR,
                "content": post.render(),
            },
        )
    except ThreadResolvedError as exc:  # disposition (1), see the module docstring
        logger.warning("gate-request post dropped (thread %r resolved): %s", thread_id, exc)
        return None, "thread-resolved"
    except MagickitMcpError as exc:
        return None, f"post-failed: {exc}"
    msg = result.get("msg") if isinstance(result, dict) else None
    return (str(msg.get("msg_id") or "") if isinstance(msg, dict) else ""), None


async def notice_auto_gate_skip(
    *,
    mcp: McpToolCaller,
    gh: RequestSource,
    budget: FireBudget,
    review_login: str,
    now: datetime,
    roster: Mapping[str, Role] | None,
    result: RequestPassResult,
    pr: GatePr,
    reason: str,
    detail: str | None,
) -> None:
    """SC-5 (T-conductor-owns-thread-state-machine msg-14773): tell a 1c skip on the PR.

    Live passes only; the caller does not call this in dry-run. The same :func:`_notice` as the
    review-request pass, event ``None``, so one comment per reason per window and an unwritable
    one lands in ``result.undeliverable`` (the digest's notice line)
    (tests/test_auto_gate.py::test_auto_gate_read_skip_is_noticed_once_per_window,
    ::test_auto_gate_read_skip_notice_is_retried_and_digested).
    """
    ctx = _Ctx(mcp, gh, budget, review_login, now, True, roster, result)
    await _notice(ctx, pr, None, reason, detail=detail, trigger="auto-gate")


async def _notice(
    ctx: _Ctx,
    pr: GatePr,
    event: int | None,
    reason: str,
    *,
    detail: str | None = None,
    trigger: str = "review-request",
) -> None:
    """Write the D6 notice once per ``(event, reason)`` in the window (v1.2 §B)."""
    row: dict[str, Any] = {"pr_ref": pr.ref.slug, "event": event, "reason": reason}
    if detail:
        row["detail"] = detail
    if not ctx.live:
        _decision(ctx, pr, "would-notice", reason)
        return
    reviews_unread = False
    try:
        since = notice_window_start(await ctx.gh.fetch_pr_reviews_strict(pr.ref), ctx.review_login)
    except Exception:  # the review list unread -> the whole PR (keeps it to one notice)
        since = None
        reviews_unread = True
    try:
        comments = await ctx.gh.list_issue_comments(pr.ref)
    except GateRequestReadError as exc:
        # Without the comments there is no de-duplication, and a notice posted blind would
        # repeat every tick. Recorded as undeliverable instead, so it still surfaces.
        _undeliverable(ctx, pr, row, f"comments-unreadable: {exc.code}", trigger)
        return
    if notice_already_posted(
        comments, event=event, reason=reason, review_login=ctx.review_login, since=since
    ):
        if reviews_unread:
            # SC-5 (T-conductor-owns-thread-state-machine msg-14778): with the window unknown the
            # matching comment may be about an incident already cleared, so it cannot stand for
            # this one. No second comment; the PR goes to the digest's notice line instead, each
            # tick while it lasts (tests/test_auto_gate.py::
            # test_old_marker_with_reviews_unread_goes_to_the_digest_each_tick). A review list
            # that reads with no gate review is not this case (::
            # test_old_marker_with_no_gate_review_yet_stays_suppressed).
            _undeliverable(ctx, pr, row, NOTICE_WINDOW_UNKNOWN, trigger)
            return
        ctx.result.noops.setdefault("notice-already-posted", []).append(pr.ref.slug)
        return
    try:
        await ctx.gh.post_issue_comment(pr.ref, render_notice(event=event, reason=reason))
    except GitHubHTTPError as exc:
        _undeliverable(ctx, pr, row, str(exc.status_code or "transport"), trigger)
        return
    ctx.result.notices.append(row)


#: The ``undeliverable`` status for a notice skipped because a matching comment was found while the
#: review list could not be read (msg-14778). Fixed text: no error body.
NOTICE_WINDOW_UNKNOWN = "notice-window-unknown"


def _undeliverable(
    ctx: _Ctx, pr: GatePr, row: dict[str, Any], status: str, trigger: str = "review-request"
) -> None:
    ctx.result.failures.append({**row, "trigger": trigger, "failure": "notice"})
    ctx.result.failures[-1]["reason"] = f"notice-undeliverable: {status} ({row['reason']})"
    ctx.result.undeliverable.append(pr.ref.slug)


def undeliverable_digest_line(refs: Collection[str]) -> str | None:
    """The digest line for notices not confirmed on the PR, or ``None``.

    Both kinds share it: a comment that could not be written (v1.1 §B) and one skipped because the
    review list was unread while a matching comment existed (``notice-window-unknown``, msg-14778).
    """
    if not refs:
        return None
    unique = sorted(set(refs))
    return f"gate-request: PR への通知を確認できない依頼 {len(unique)} 件: {', '.join(unique)}"


__all__ = [
    "NOTICE_WINDOW_UNKNOWN",
    "RECEIVING_OWNER",
    "RECEIVING_TAGS",
    "WAIT_QUEUED_BEHIND",
    "WAIT_TICK_SLOTS",
    "FireBudget",
    "RequestPassResult",
    "RequestSource",
    "RequestTarget",
    "notice_auto_gate_skip",
    "run_request_pass",
    "undeliverable_digest_line",
]
