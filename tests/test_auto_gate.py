"""1c: T-gate-fires-on-pr-open. Parser tables are msg-7487 to msg-7495, U1/U2 msg-7501, the pass
msg-7619 + msg-7735, and the fire record msg-7737.
"""

from __future__ import annotations

import asyncio
import dataclasses
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from legacy_none_time import PRE_CUTOFF

from spirrow_mindwire import orchestrator as orchestrator_module
from spirrow_mindwire.conductor import handoff as handoff_mod
from spirrow_mindwire.conductor.gate_records import RELAY_AUTHOR, render_relay_heading
from spirrow_mindwire.conductor.handoff import HandoffKind, resolve_handoff
from spirrow_mindwire.github.client import (
    GatePr,
    GatePrListing,
    GateRequestReadError,
    GitHubClient,
    GitHubHTTPError,
    IssueCommentInfo,
    OpenPrListingError,
    PrRef,
    ReviewInfo,
    ReviewRequestEvent,
)
from spirrow_mindwire.magickit.client import MagickitMcpError, ThreadResolvedError
from spirrow_mindwire.pr_event_advance.auto_gate.__main__ import (
    AutoGateConfigError,
    cap_digest_line,
    known_projects,
    parse_auto_gate_config,
    resolve_targets,
)
from spirrow_mindwire.pr_event_advance.auto_gate.decide import (
    THREAD_LINE_RE,
    AutoGateNoop,
    ThreadLink,
    already_fired,
    has_gate_hold,
    is_bot_author,
    prefilter,
    render_marker,
    resolve_thread_link,
    tail_decision,
)
from spirrow_mindwire.pr_event_advance.auto_gate.request import request_post
from spirrow_mindwire.pr_event_advance.auto_gate.request_runner import (
    RECEIVING_OWNER,
    WAIT_QUEUED_BEHIND,
    undeliverable_digest_line,
)
from spirrow_mindwire.pr_event_advance.auto_gate.runner import (
    AutoGateConfig,
    DailyCounterStore,
    PassReport,
    RepoTarget,
    run_pass,
)
from spirrow_mindwire.pr_event_advance.decide import PR_EVENT_RELAY_AUTHOR, Post
from spirrow_mindwire.repo_projects import (
    RepoProjectMap,
    build_repo_project_map,
    parse_remote_url,
    repo_key,
)
from spirrow_mindwire.value_objects import Role

pytestmark = pytest.mark.anyio

_REPO = "acme/widgets"
_LOGIN = "spirrowgames-ops"
_NOW = datetime(2026, 11, 1, 3, 0, tzinfo=UTC)  # 12:00 JST on 2026-11-01
_TODAY = "2026-11-01"
_TARGET = RepoTarget("proj", "acme", "widgets")
#: acme/widgets belongs to "proj" only, and hub-repo to "hub" (msg-8032: the shared table).
_REPO_MAP = RepoProjectMap(
    candidates={
        repo_key("acme", "widgets"): frozenset({"proj"}),
        repo_key("acme", "hub-repo"): frozenset({"hub"}),
    }
)
_LIVE = AutoGateConfig(live=True)
_ROSTER = {"Bohr": Role.PROPOSER, "Heisenberg": Role.IMPLEMENTER, "Einstein": Role.NAYSAYER}
_HEAD = "703b836737f29fe0f4139d86d2d02077c662ce5f"
_OLD = "1111111111111111111111111111111111111111"


def _pr(
    number: int = 7,
    *,
    body: str = "Thread: T-x",
    draft: bool = False,
    base: str = "main",
    login: str = "dev",
    user_type: str = "User",
    head: str = _HEAD,
) -> GatePr:
    return GatePr(
        ref=PrRef("acme", "widgets", number),
        draft=draft,
        head_sha=head,
        base_ref=base,
        body=body,
        author_login=login,
        author_type=user_type,
        created_at=datetime(2026, 10, 1, tzinfo=UTC),
    )


def _msg(content: str, author: str = "Bohr", msg_id: str = "msg-1") -> dict[str, Any]:
    return {
        "author": author,
        "content": content,
        "msg_id": msg_id,
        "timestamp": "2026-10-31T00:00:00Z",
    }


class FakeMcp:
    def __init__(
        self,
        threads: dict[str, list[dict[str, Any]]] | None = None,
        *,
        fail_posts: dict[str, Exception] | None = None,
        statuses: dict[str, str] | None = None,
    ) -> None:
        self.threads = threads if threads is not None else {"T-x": [_msg("done\n\nNEXT: none")]}
        self.fail_posts = fail_posts or {}
        self.statuses = statuses or {}
        self.posts: list[dict[str, Any]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        thread_id = arguments["thread_id"]
        if name == "chatroom_get_thread":
            if thread_id not in self.threads:
                raise MagickitMcpError("no such thread")
            return {
                "messages": self.threads[thread_id],
                "thread": {"status": self.statuses.get(thread_id, "active")},
            }
        assert name == "chatroom_post_message"
        ref = arguments["content"].splitlines()[0].rsplit(" ", 1)[-1]
        if ref in self.fail_posts:
            raise self.fail_posts[ref]
        self.posts.append(arguments)
        self.threads[thread_id].append(
            _msg(arguments["content"], arguments["author"], f"msg-{len(self.posts) + 100}")
        )
        return {"msg": {"msg_id": f"msg-{len(self.posts) + 100}"}}


class FakeGh:
    def __init__(
        self,
        prs: list[GatePr],
        *,
        reviews: list[ReviewInfo] | None = None,
        review_error: Exception | None = None,
    ) -> None:
        self.prs = prs
        self.reviews = reviews or []
        self.review_error = review_error
        self.list_calls = 0
        self.review_calls = 0
        # The review-request trigger's reads (T-gate-fires-on-review-request). Unused unless a
        # PR's ``requested_logins`` names the review login.
        self.events: dict[int, list[ReviewRequestEvent]] = {}
        self.timeline_error: Exception | None = None
        self.comments: dict[int, list[IssueCommentInfo]] = {}
        self.comments_error: Exception | None = None
        self.comment_post_error: Exception | None = None
        self.timeline_calls = 0
        self.comment_clock = _NOW

    async def list_open_gate_prs(self, owner: str, repo: str) -> GatePrListing:
        self.list_calls += 1
        return GatePrListing(prs=tuple(self.prs), examined=len(self.prs))

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        self.review_calls += 1
        if self.review_error is not None:
            raise self.review_error
        return self.reviews

    async def fetch_review_request_events(self, pr: PrRef) -> list[ReviewRequestEvent]:
        self.timeline_calls += 1
        if self.timeline_error is not None:
            raise self.timeline_error
        return list(self.events.get(pr.number, []))

    async def list_issue_comments(self, pr: PrRef) -> list[IssueCommentInfo]:
        if self.comments_error is not None:
            raise self.comments_error
        return list(self.comments.get(pr.number, []))

    async def post_issue_comment(self, pr: PrRef, body: str) -> None:
        if self.comment_post_error is not None:
            raise self.comment_post_error
        self.comments.setdefault(pr.number, []).append(
            IssueCommentInfo(body=body, author_login=_LOGIN, created_at=self.comment_clock)
        )


async def _run(
    mcp: FakeMcp,
    gh: FakeGh,
    tmp_path: Path,
    *,
    config: AutoGateConfig = _LIVE,
    now: datetime = _NOW,
    roster: dict[str, Role] | None = _ROSTER,
) -> PassReport:
    return await run_pass(
        mcp=mcp,
        gh=gh,
        targets=[_TARGET],
        config=config,
        store=DailyCounterStore(tmp_path / "state" / "auto-gate-daily.json"),
        review_login=_LOGIN,
        now=now,
        known_projects={"proj"},
        repo_map=_REPO_MAP,
        roster=roster,
    )


def _seed(tmp_path: Path, fired: int, date_jst: str = _TODAY) -> Path:
    path = tmp_path / "state" / "auto-gate-daily.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"date_jst": date_jst, "fired": fired}), encoding="utf-8")
    return path


def _fired_state(tmp_path: Path) -> Any:
    return json.loads((tmp_path / "state" / "auto-gate-daily.json").read_text(encoding="utf-8"))


def _posted_refs(mcp: FakeMcp) -> list[str]:
    return [p["content"].splitlines()[0].rsplit(" ", 1)[-1] for p in mcp.posts]


# ---- the PR-body grammar ------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "body",
    [
        "Gate: hold",
        "Gate: hold  ",
        "Gate: hold\r\n",
        "x\rGate: hold\ry",
        "GATE:HOLD",
        "gate:HOLD",
        "\u00a0Gate: hold",
        "\ufeffGate: hold",
        "Gate: hold until mw#463 merges",
        "Gate: hold(API待ち)",
        "Gate: hold待ち",
        "```\nGate: hold\n```",  # O3: fences are not tracked, and this errs toward not firing
    ],
)
def test_gate_hold_matches(body: str) -> None:
    assert has_gate_hold(body)


@pytest.mark.parametrize(
    "body", ["> Gate: hold", "Gate: holder", "Gate: hold-out", "see Gate: hold", ""]
)
def test_gate_hold_does_not_match(body: str) -> None:
    assert not has_gate_hold(body)


@pytest.mark.parametrize(
    ("line", "expected"),
    [
        ("Thread: T-foo", "T-foo"),
        ("Thread:T-foo", "T-foo"),
        ("THREAD: T-foo", "T-foo"),
        ("Thread: T-FooBar", "T-FooBar"),
        ("Thread: T-foo # backend用", "T-foo"),
        ("Thread: T-123 (draft)", "T-123"),
        ("Thread: T-123(draft)", "T-123"),
        ("Thread: T-foo T-foo", "T-foo"),
        ("Thread: T-foo.", "T-foo"),
        ("Thread: T-foo。", "T-foo"),
        ("Thread: T-foo. 修正完了", "T-foo"),
        ("Thread: T-foo.修正完了", "T-foo"),
        ("Thread: [T-foo]", "T-foo"),
        ("Thread: (T-foo)", "T-foo"),
        ("Thread: `T-foo`", "T-foo"),
        ("Thread: 「T-foo」", "T-foo"),
        ("Thread: {T-foo}", "T-foo"),
        ("Thread: 【T-foo】", "T-foo"),
        ("Thread: ( T-foo )", "T-foo"),
        ("Thread: 下記参照 T-foo", "T-foo"),
        ("Thread: T-foo: backend", "T-foo"),
        ("Thread: T-foo!", "T-foo"),
        ("Thread: T-foo#msg-123", "T-foo"),
        ("Thread: T-pr-review-spirrow-mindwire-194", "T-pr-review-spirrow-mindwire-194"),
        ("Thread: T-foo  \r\n", "T-foo"),
    ],
)
def test_thread_line_resolves(line: str, expected: str) -> None:
    assert resolve_thread_link(line).thread_id == expected


@pytest.mark.parametrize(
    "line",
    [
        "Thread: foo",
        "Thread: 未定",
        "Thread:",
        "Thread: t-foo",
        "Thread: T-foo.bar",
        "Thread: xT-a",
    ],
)
def test_thread_line_unparsed_keeps_the_line_for_the_log(line: str) -> None:
    link = resolve_thread_link(line)
    assert link.noop is AutoGateNoop.THREAD_LINE_UNPARSED
    assert link.unparsed_lines == (line.strip(),)


@pytest.mark.parametrize(
    "body",
    [
        "Thread: T-foo,T-bar",
        "Thread: [T-foo] [T-bar]",
        "Thread: T-foo # T-old の後継",
        "Thread: T-foo\nThread: T-bar",
        "Thread: T-foo\nCloses-thread: T-bar",
    ],
)
def test_two_ids_are_ambiguous(body: str) -> None:
    link = resolve_thread_link(body)
    assert link.noop is AutoGateNoop.AMBIGUOUS
    assert len(link.ids) == 2


def test_thread_and_closes_thread_naming_one_id_is_that_id() -> None:
    assert resolve_thread_link("Thread: T-foo\nCloses-thread: T-foo").thread_id == "T-foo"


def test_closes_thread_alone_links() -> None:
    assert resolve_thread_link("Closes-thread: T-foo").thread_id == "T-foo"


def test_no_line_at_all_is_no_thread() -> None:
    assert resolve_thread_link("just a body").noop is AutoGateNoop.NO_THREAD


def test_quoted_thread_line_is_not_read() -> None:
    assert resolve_thread_link("> Thread: T-foo").noop is AutoGateNoop.NO_THREAD


@pytest.mark.parametrize(
    "quote",
    [
        "> Closes-thread: T-foo",
        ">Closes-thread: T-foo",
        "  > Closes-thread: T-foo",
        ">> Closes-thread: T-foo",
    ],
)
def test_quoted_closes_thread_line_is_not_read(quote: str) -> None:
    """The regex runs on the raw body, so its ``^`` anchor is what keeps a quote out."""
    assert resolve_thread_link(quote).noop is AutoGateNoop.NO_THREAD
    for body in (f"Thread: T-bar\n\n{quote}\n", f"{quote}\r\nThread: T-bar"):
        link = resolve_thread_link(body)
        assert link.noop is None
        assert link.thread_id == "T-bar"


def test_unclosed_fence_does_not_hide_the_line_below_it() -> None:
    assert resolve_thread_link("```\ncode\nThread: T-foo").thread_id == "T-foo"


def test_thread_regex_compiles_with_scoped_flag_only_on_the_keyword() -> None:
    assert THREAD_LINE_RE.match("THREAD: T-foo") is not None
    assert resolve_thread_link("THREAD: T-foo").thread_id == "T-foo"
    assert resolve_thread_link("Thread: t-foo").noop is AutoGateNoop.THREAD_LINE_UNPARSED


# ---- prefilter ------------------------------------------------------------------------------ #


@pytest.mark.parametrize(
    ("pr", "expected"),
    [
        (_pr(draft=True), AutoGateNoop.DRAFT),
        (_pr(login="dependabot[bot]"), AutoGateNoop.BOT_AUTHOR),
        (_pr(login="github-actions[bot]"), AutoGateNoop.BOT_AUTHOR),
        (_pr(login="renovate", user_type="Bot"), AutoGateNoop.BOT_AUTHOR),
        (_pr(base="feature/x"), AutoGateNoop.STACKED),
        (_pr(body="Thread: T-x\nGate: hold"), AutoGateNoop.HOLD),
    ],
)
def test_prefilter_noops(pr: GatePr, expected: AutoGateNoop) -> None:
    assert prefilter(pr, ("main", "develop")) is expected


@pytest.mark.parametrize("base", ["main", "develop"])
def test_prefilter_passes_gate_bases(base: str) -> None:
    result = prefilter(_pr(base=base), ("main", "develop"))
    assert isinstance(result, ThreadLink)
    assert result.thread_id == "T-x"


def test_bot_rule_reads_login_suffix_and_type() -> None:
    assert is_bot_author("x[bot]", "User")
    assert is_bot_author("x", "Bot")
    assert not is_bot_author("bot", "User")


# ---- the fire record (msg-7737) --------------------------------------------------------------- #


def _marker_post(repo: str = _REPO, pr: int = 7) -> dict[str, Any]:
    return _msg(f"heading\n\n{render_marker(repo=repo, pr=pr)}\nNEXT: human", PR_EVENT_RELAY_AUTHOR)


def test_marker_from_the_relay_is_a_record() -> None:
    assert already_fired([_marker_post()], repo=_REPO, number=7)


@pytest.mark.parametrize("post", [_marker_post(pr=8), _marker_post(repo="acme/other")])
def test_a_record_for_another_pr_or_repo_does_not_count(post: dict[str, Any]) -> None:
    assert not already_fired([post], repo=_REPO, number=7)


def test_a_human_quoting_the_marker_is_not_a_record() -> None:
    marker = render_marker(repo=_REPO, pr=7)
    assert not already_fired([_msg(f"{marker}\n\nNEXT: human", "human")], repo=_REPO, number=7)
    assert not already_fired(
        [_msg(f"> {marker}\n\nNEXT: human", PR_EVENT_RELAY_AUTHOR)], repo=_REPO, number=7
    )


def test_manual_final_line_counts() -> None:
    assert already_fired([_msg("PR ready\n\nNEXT: pr-review acme/widgets#7")], repo=_REPO, number=7)


def test_manual_final_line_counts_under_the_loops_source_comment() -> None:
    body = "PR ready\n\nNEXT: pr-review acme/widgets#7\n\n<!-- source: tools=3 -->"
    assert already_fired([_msg(body)], repo=_REPO, number=7)


def test_manual_line_mid_body_does_not_count() -> None:
    body = "earlier: NEXT: pr-review acme/widgets#7\nNEXT: pr-review acme/widgets#7\nmore text"
    assert not already_fired([_msg(body)], repo=_REPO, number=7)


def test_manual_line_for_another_pr_does_not_count() -> None:
    assert not already_fired([_msg("NEXT: pr-review acme/widgets#8")], repo=_REPO, number=7)


# ---- the post itself ------------------------------------------------------------------------ #


def test_post_has_marker_directly_above_next_and_routes_to_the_gate() -> None:
    # The idle legacy tail 1c was built for: a ``NEXT: none`` posted before boundary 5.
    decision = tail_decision(
        "NEXT: none", repo=_REPO, number=7, roster=_ROSTER, posted_at=PRE_CUTOFF
    )
    assert isinstance(decision, Post)
    lines = decision.render().splitlines()
    assert lines[-1] == "NEXT: pr-review acme/widgets#7"
    assert lines[-2] == render_marker(repo=_REPO, pr=7)
    handoff = resolve_handoff(decision.render(), {})
    assert handoff.kind is HandoffKind.PR_REVIEW
    assert handoff.token == "acme/widgets#7"


@pytest.mark.parametrize("token", ["none", "operator", "None"])
def test_idle_tail_fires(token: str) -> None:
    decision = tail_decision(
        f"NEXT: {token}", repo=_REPO, number=7, roster=_ROSTER, posted_at=PRE_CUTOFF
    )
    assert isinstance(decision, Post)


@pytest.mark.parametrize(
    "tail",
    ["NEXT: human", "MERGE-WAIT: x\nNEXT: human", "NEXT: Heisenberg", "NEXT: pr-review a/b#1", "x"],
)
def test_busy_tail_queues(tail: str) -> None:
    assert tail_decision(tail, repo=_REPO, number=7, roster=_ROSTER) is AutoGateNoop.QUEUED_BEHIND


# ---- the pass: msg-7735 table ------------------------------------------------------------------ #


async def test_old_noops_do_not_use_slots(tmp_path: Path) -> None:
    prs = [
        _pr(1, login="dependabot[bot]"),
        _pr(2, body="Thread: T-x\nGate: hold"),
        _pr(3, body="no link"),
        _pr(4),
    ]
    mcp = FakeMcp()
    report = await _run(mcp, FakeGh(prs), tmp_path)
    assert _posted_refs(mcp) == ["acme/widgets#4"]
    assert report.fired == 1


async def test_five_targets_fire_oldest_three_then_the_rest(tmp_path: Path) -> None:
    prs = [_pr(n, body=f"Thread: T-{n}") for n in (5, 3, 1, 4, 2)]
    threads = {f"T-{n}": [_msg("NEXT: none")] for n in range(1, 6)}
    mcp = FakeMcp(threads)
    first = await _run(mcp, FakeGh(prs), tmp_path)
    assert _posted_refs(mcp) == ["acme/widgets#1", "acme/widgets#2", "acme/widgets#3"]
    assert first.fired == 3
    second = await _run(mcp, FakeGh(prs), tmp_path)
    assert _posted_refs(mcp)[3:] == ["acme/widgets#4", "acme/widgets#5"]
    assert second.fired == 5
    assert second.noops["already-auto-fired"] == [
        "acme/widgets#1",
        "acme/widgets#2",
        "acme/widgets#3",
    ]


async def test_cap_minus_one_fires_one_and_next_tick_fires_nothing(tmp_path: Path) -> None:
    _seed(tmp_path, 29)
    prs = [_pr(n, body=f"Thread: T-{n}") for n in (1, 2, 3)]
    mcp = FakeMcp({f"T-{n}": [_msg("NEXT: none")] for n in (1, 2, 3)})
    gh = FakeGh(prs)
    await _run(mcp, gh, tmp_path)
    assert _posted_refs(mcp) == ["acme/widgets#1"]
    assert _fired_state(tmp_path)["fired"] == 30
    assert gh.list_calls == 1
    report = await _run(mcp, gh, tmp_path)
    # T-gate-fires-on-review-request M6: a capped day still lists, so a review request is told
    # the cap once. 1c itself judges nothing and posts nothing.
    assert gh.list_calls == 2
    assert report.examined == 0
    assert report.status == "cap_reached"
    assert report.message == "auto-gate: daily cap reached (30/30), pass skipped"
    assert len(mcp.posts) == 1


async def test_failed_post_is_recorded_uses_no_slot_and_is_retried(tmp_path: Path) -> None:
    prs = [_pr(n, body=f"Thread: T-{n}") for n in (1, 2, 3, 4)]
    mcp = FakeMcp(
        {f"T-{n}": [_msg("NEXT: none")] for n in (1, 2, 3, 4)},
        fail_posts={"acme/widgets#1": MagickitMcpError("boom")},
    )
    gh = FakeGh(prs)
    report = await _run(mcp, gh, tmp_path)
    assert _posted_refs(mcp) == ["acme/widgets#2", "acme/widgets#3", "acme/widgets#4"]
    assert report.fired == 3
    assert report.failures[0]["pr_ref"] == "acme/widgets#1"
    assert mcp.threads["T-1"] == [_msg("NEXT: none")]  # no record, so it stays eligible
    mcp.fail_posts = {}
    await _run(mcp, gh, tmp_path)
    assert _posted_refs(mcp)[-1] == "acme/widgets#1"


async def test_failed_post_is_not_counted(tmp_path: Path) -> None:
    mcp = FakeMcp(fail_posts={"acme/widgets#7": MagickitMcpError("boom")})
    report = await _run(mcp, FakeGh([_pr()]), tmp_path)
    assert report.fired == 0
    assert not (tmp_path / "state" / "auto-gate-daily.json").exists()


async def test_resolved_thread_at_write_time_is_reported_not_raised(tmp_path: Path) -> None:
    mcp = FakeMcp(fail_posts={"acme/widgets#7": ThreadResolvedError("resolved")})
    report = await _run(mcp, FakeGh([_pr()]), tmp_path)
    assert report.failures[0]["reason"] == "thread-resolved"
    assert report.fired == 0


async def test_dry_run_judges_all_posts_nothing_writes_nothing(tmp_path: Path) -> None:
    _seed(tmp_path, 30)  # dry-run is not stopped by the cap
    prs = [_pr(n, body=f"Thread: T-{n}") for n in range(1, 6)]
    mcp = FakeMcp({f"T-{n}": [_msg("NEXT: none")] for n in range(1, 6)})
    report = await _run(mcp, FakeGh(prs), tmp_path, config=AutoGateConfig())
    assert [d["result"] for d in report.decisions] == ["would-fire"] * 5
    assert mcp.posts == []
    assert _fired_state(tmp_path) == {"date_jst": _TODAY, "fired": 30}
    assert report.as_dict()["mode"] == "dry-run"


async def test_dry_run_is_the_default() -> None:
    assert AutoGateConfig().live is False
    assert parse_auto_gate_config({}).live is False


async def test_live_noops_collapse_to_one_entry_per_reason(tmp_path: Path) -> None:
    prs = [_pr(1, draft=True), _pr(2, draft=True), _pr(3, base="feature/x")]
    report = await _run(FakeMcp(), FakeGh(prs), tmp_path)
    out = report.as_dict()
    assert out["noops"] == {
        "draft": ["acme/widgets#1", "acme/widgets#2"],
        "stacked": ["acme/widgets#3"],
    }
    assert "decisions" not in out


# ---- the pass: msg-7619 counter ---------------------------------------------------------------- #


async def test_jst_date_change_resets_and_lists(tmp_path: Path) -> None:
    _seed(tmp_path, 30, "2026-10-31")
    mcp = FakeMcp()
    gh = FakeGh([_pr()])
    report = await _run(mcp, gh, tmp_path)
    assert gh.list_calls == 1
    assert report.fired == 1
    assert _fired_state(tmp_path)["date_jst"] == _TODAY


async def test_the_date_boundary_is_jst_not_utc(tmp_path: Path) -> None:
    _seed(tmp_path, 30, _TODAY)
    # 2026-11-01 15:30 UTC is already 2026-11-02 00:30 JST.
    report = await _run(
        FakeMcp(), FakeGh([_pr()]), tmp_path, now=datetime(2026, 11, 1, 15, 30, tzinfo=UTC)
    )
    assert report.status == "ran"
    assert report.date_jst == "2026-11-02"


async def test_thirty_first_is_refused(tmp_path: Path) -> None:
    _seed(tmp_path, 30)
    mcp = FakeMcp()
    report = await _run(mcp, FakeGh([_pr()]), tmp_path)
    assert report.status == "cap_reached"
    assert mcp.posts == []


async def test_corrupt_counter_fails_closed_live(tmp_path: Path) -> None:
    path = _seed(tmp_path, 1)
    path.write_text("{not json", encoding="utf-8")
    mcp = FakeMcp()
    gh = FakeGh([_pr()])
    report = await _run(mcp, gh, tmp_path)
    assert report.status == "counter_unreadable"
    assert gh.list_calls == 0
    assert mcp.posts == []


async def test_counter_write_failure_never_double_fires(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def boom(self: DailyCounterStore, counter: Any) -> None:
        raise OSError("disk")

    monkeypatch.setattr(DailyCounterStore, "save", boom)
    mcp = FakeMcp()
    gh = FakeGh([_pr()])
    first = await _run(mcp, gh, tmp_path)
    assert len(mcp.posts) == 1
    assert "counter-write" in first.failures[0]["reason"]
    second = await _run(mcp, gh, tmp_path)
    assert len(mcp.posts) == 1
    assert second.noops["already-auto-fired"] == ["acme/widgets#7"]


# ---- the pass: msg-7737 table ------------------------------------------------------------------ #


async def test_record_and_no_verdict_is_noop_and_reads_no_reviews(tmp_path: Path) -> None:
    mcp = FakeMcp({"T-x": [_marker_post(), _msg("NEXT: none")]})
    gh = FakeGh([_pr()])
    report = await _run(mcp, gh, tmp_path)
    assert report.noops == {"already-auto-fired": ["acme/widgets#7"]}
    assert mcp.posts == []
    assert gh.review_calls == 0


async def test_head_moved_after_the_record_stays_noop(tmp_path: Path) -> None:
    mcp = FakeMcp({"T-x": [_marker_post(), _msg("NEXT: none")]})
    report = await _run(mcp, FakeGh([_pr(head=_OLD)]), tmp_path)
    assert report.noops == {"already-auto-fired": ["acme/widgets#7"]}
    assert mcp.posts == []


def _review(commit: str, state: str = "CHANGES_REQUESTED", login: str = _LOGIN) -> ReviewInfo:
    return ReviewInfo(login=login, state=state, commit_id=commit, submitted_at="2026-10-30T00:00Z")


async def test_current_head_review_is_already_gated(tmp_path: Path) -> None:
    mcp = FakeMcp()
    report = await _run(mcp, FakeGh([_pr()], reviews=[_review(_HEAD)]), tmp_path)
    assert report.noops == {"already-gated": ["acme/widgets#7"]}
    assert mcp.posts == []


async def test_current_head_relay_verdict_is_already_gated(tmp_path: Path) -> None:
    verdict = _msg(
        f"{render_relay_heading('acme/widgets#7', _HEAD)}\n\nVERDICT: approve\n\nNEXT: none",
        RELAY_AUTHOR,
    )
    gh = FakeGh([_pr()])
    report = await _run(FakeMcp({"T-x": [verdict]}), gh, tmp_path)
    assert report.noops == {"already-gated": ["acme/widgets#7"]}
    assert gh.review_calls == 0


async def test_old_head_only_verdict_fires_once(tmp_path: Path) -> None:
    """The vw#339 shape, called out in msg-7737 as a fire to check in the dry-run."""
    mcp = FakeMcp()
    gh = FakeGh([_pr()], reviews=[_review(_OLD)])
    await _run(mcp, gh, tmp_path)
    assert len(mcp.posts) == 1
    report = await _run(mcp, gh, tmp_path)
    assert len(mcp.posts) == 1
    assert report.noops == {"already-auto-fired": ["acme/widgets#7"]}


@pytest.mark.parametrize(
    "review",
    [_review(_HEAD, login="copilot"), _review(_HEAD, state="DISMISSED")],
)
async def test_other_reviewers_and_dismissed_reviews_are_not_verdicts(
    tmp_path: Path, review: ReviewInfo
) -> None:
    mcp = FakeMcp()
    await _run(mcp, FakeGh([_pr()], reviews=[review]), tmp_path)
    assert len(mcp.posts) == 1


async def test_unreadable_reviews_fail_closed_for_that_pr_only(tmp_path: Path) -> None:
    mcp = FakeMcp()
    gh = FakeGh([_pr()], review_error=RuntimeError("503"))
    report = await _run(mcp, gh, tmp_path)
    assert mcp.posts == []
    assert report.failures[0]["reason"].startswith("gh-error")


# ---- the pass: other rows ---------------------------------------------------------------------- #


async def test_finished_thread_is_a_noop(tmp_path: Path) -> None:
    mcp = FakeMcp(statuses={"T-x": "resolved"})
    report = await _run(mcp, FakeGh([_pr()]), tmp_path)
    assert report.noops == {"thread-finished": ["acme/widgets#7"]}
    assert mcp.posts == []


async def test_unreadable_thread_is_reported(tmp_path: Path) -> None:
    report = await _run(FakeMcp({}), FakeGh([_pr()]), tmp_path)
    assert report.failures[0]["reason"].startswith("thread-unreadable")


async def test_unparsed_and_ambiguous_lines_reach_the_log(tmp_path: Path) -> None:
    prs = [_pr(1, body="Thread: 未定"), _pr(2, body="Thread: T-a,T-b")]
    report = await _run(FakeMcp(), FakeGh(prs), tmp_path)
    assert report.details[0]["lines"] == ["Thread: 未定"]
    assert report.details[1]["ids"] == ["T-a", "T-b"]
    json.dumps(report.as_dict(), ensure_ascii=True)


async def test_queued_behind_reports_the_fields_msg_7485_names(tmp_path: Path) -> None:
    mcp = FakeMcp({"T-x": [_msg("NEXT: Heisenberg", msg_id="msg-55")]})
    report = await _run(mcp, FakeGh([_pr()]), tmp_path)
    detail = report.details[0]
    assert detail["reason"] == "queued-behind"
    assert detail["thread_id"] == "T-x"
    assert detail["tail_next"] == "Heisenberg"
    assert detail["tail_msg_id"] == "msg-55"
    assert detail["waiting_since"].startswith("2026-10-31")


# ---- a settled tail the roster refuses (T-done-disposition-auto-close msg-8218 §2b-2) -------- #


@pytest.mark.parametrize(
    ("content", "field", "refusal"),
    [
        (
            "x\nBLOCKED-ON: pr a/b#1\nNEXT: Heisenberg",
            None,
            "terminal-form-refused: blocked_on_bad_wake",
        ),
        ("x\n\nSTOP: done", "Bohr", "terminal-form-refused: field_conflict"),
    ],
)
async def test_a_settled_tail_the_roster_refuses_is_held_not_fired(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    content: str,
    field: str | None,
    refusal: str,
) -> None:
    # The pass reads the tail's own ``next_participant`` field and the roster; the head is left
    # for the park-wake tick's notice instead of being buried under a gate fire.
    monkeypatch.setattr(handoff_mod, "ACCEPT_NEW_FORMS", True)
    tail = _msg(content, msg_id="msg-60")
    if field is not None:
        tail["next_participant"] = field
    mcp = FakeMcp({"T-x": [tail]})
    report = await _run(mcp, FakeGh([_pr()]), tmp_path)
    assert mcp.posts == []
    assert report.noops["queued-behind"] == ["acme/widgets#7"]
    (detail,) = report.details
    assert detail["tail_refusal"] == refusal
    assert detail["tail_msg_id"] == "msg-60"


@pytest.mark.parametrize("roster", [None, {}])
async def test_without_a_roster_a_settled_tail_is_held(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, roster: dict[str, Role] | None
) -> None:
    monkeypatch.setattr(handoff_mod, "ACCEPT_NEW_FORMS", True)
    mcp = FakeMcp({"T-x": [_msg("x\n\nSTOP: done")]})
    report = await _run(mcp, FakeGh([_pr()]), tmp_path, roster=roster)
    assert mcp.posts == []
    assert report.details[0]["tail_refusal"] == "roster-unavailable"


async def test_a_settled_tail_the_roster_accepts_still_fires(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(handoff_mod, "ACCEPT_NEW_FORMS", True)
    mcp = FakeMcp({"T-x": [_msg("x\n\nSTOP: done")]})
    report = await _run(mcp, FakeGh([_pr()]), tmp_path)
    assert len(mcp.posts) == 1
    assert report.posted[0]["pr_ref"] == "acme/widgets#7"


async def test_without_a_roster_a_legacy_idle_tail_still_fires(tmp_path: Path) -> None:
    # The roster is read only for a terminal form; ``NEXT: none`` keeps its pre-change reading.
    mcp = FakeMcp()
    await _run(mcp, FakeGh([_pr()]), tmp_path, roster=None)
    assert len(mcp.posts) == 1


async def test_one_repos_listing_failure_costs_only_that_repo(tmp_path: Path) -> None:
    class Flaky(FakeGh):
        async def list_open_gate_prs(self, owner: str, repo: str) -> GatePrListing:
            if repo == "broken":
                raise OpenPrListingError("down", outcome="http_error")
            return await super().list_open_gate_prs(owner, repo)

    mcp = FakeMcp()
    report = await run_pass(
        mcp=mcp,
        gh=Flaky([_pr()]),
        targets=[RepoTarget("proj", "acme", "broken"), _TARGET],
        config=_LIVE,
        store=DailyCounterStore(tmp_path / "c.json"),
        review_login=_LOGIN,
        now=_NOW,
        known_projects={"proj"},
        repo_map=_REPO_MAP,
        roster=_ROSTER,
    )
    assert report.list_errors[0]["repo"] == "acme/broken"
    assert len(mcp.posts) == 1


# ---- msg-7485: two PRs on one thread, the three orders ---------------------------------- #


async def test_second_pr_fires_after_the_first_merges_with_none(tmp_path: Path) -> None:
    mcp = FakeMcp()
    gh = FakeGh([_pr(1), _pr(2)])
    await _run(mcp, gh, tmp_path)
    assert _posted_refs(mcp) == ["acme/widgets#1"]
    report = await _run(mcp, gh, tmp_path)  # 1 is in flight: the tail is its pr-review
    assert report.noops["queued-behind"] == ["acme/widgets#2"]
    mcp.threads["T-x"].append(_msg("APPROVE\nMERGE-WAIT: x\nNEXT: human", RELAY_AUTHOR))
    assert (await _run(mcp, gh, tmp_path)).noops["queued-behind"] == ["acme/widgets#2"]
    mcp.threads["T-x"].append(_msg("merged\n\nNEXT: none", PR_EVENT_RELAY_AUTHOR))
    await _run(mcp, gh, tmp_path)
    assert _posted_refs(mcp) == ["acme/widgets#1", "acme/widgets#2"]


async def test_second_pr_waits_through_request_changes(tmp_path: Path) -> None:
    mcp = FakeMcp()
    gh = FakeGh([_pr(1), _pr(2)])
    await _run(mcp, gh, tmp_path)
    mcp.threads["T-x"].append(_msg("RC\n\nNEXT: Heisenberg", RELAY_AUTHOR))
    assert (await _run(mcp, gh, tmp_path)).noops["queued-behind"] == ["acme/widgets#2"]
    mcp.threads["T-x"].append(_msg("fixed\n\nNEXT: pr-review acme/widgets#1", "Heisenberg"))
    assert (await _run(mcp, gh, tmp_path)).noops["queued-behind"] == ["acme/widgets#2"]
    mcp.threads["T-x"].append(_msg("merged\n\nNEXT: none", PR_EVENT_RELAY_AUTHOR))
    await _run(mcp, gh, tmp_path)
    assert _posted_refs(mcp)[-1] == "acme/widgets#2"


async def test_second_pr_fires_after_close_and_proposers_none(tmp_path: Path) -> None:
    mcp = FakeMcp()
    gh = FakeGh([_pr(1), _pr(2)])
    await _run(mcp, gh, tmp_path)
    mcp.threads["T-x"].append(_msg("closed\n\nNEXT: Bohr", PR_EVENT_RELAY_AUTHOR))
    assert (await _run(mcp, gh, tmp_path)).noops["queued-behind"] == ["acme/widgets#2"]
    mcp.threads["T-x"].append(_msg("STOP: done\nNEXT: none", "Bohr"))
    await _run(mcp, gh, tmp_path)
    assert _posted_refs(mcp)[-1] == "acme/widgets#2"


# ---- configuration and CLI helpers ----------------------------------------------------------- #


def test_config_reads_every_key() -> None:
    config = parse_auto_gate_config(
        {"auto_gate": {"mode": "on", "auto_gate_daily_cap": 5, "gate_bases": ["trunk"]}}
    )
    assert config == AutoGateConfig(live=True, daily_cap=5, gate_bases=("trunk",))


def test_config_defaults_are_the_design_values() -> None:
    assert parse_auto_gate_config({"auto_gate": {}}) == AutoGateConfig(
        live=False, daily_cap=30, gate_bases=("main", "develop")
    )


@pytest.mark.parametrize(
    "raw",
    [
        [],
        {"mode": "maybe"},
        {"auto_gate_daily_cap": -1},
        {"auto_gate_daily_cap": True},
        {"gate_bases": []},
        {"gate_bases": "main"},
    ],
)
def test_bad_config_is_refused(raw: Any) -> None:
    with pytest.raises(AutoGateConfigError):
        parse_auto_gate_config({"auto_gate": raw})


@pytest.mark.parametrize(
    "url",
    [
        "https://github.com/acme/widgets.git\n",
        "https://github.com/acme/widgets",
        "git@github.com:acme/widgets.git",
    ],
)
def test_remote_url(url: str) -> None:
    assert parse_remote_url(url) == ("acme", "widgets")


def test_non_github_remote_is_none() -> None:
    assert parse_remote_url("https://example.com/acme/widgets.git") is None


def test_cap_line_shows_today_and_yesterday_only() -> None:
    def report(capped: str) -> PassReport:
        return PassReport(cap=30, capped_on=capped)

    assert "2026-11-01" in (cap_digest_line(report(_TODAY), _NOW) or "")
    assert cap_digest_line(report("2026-10-31"), _NOW) is not None
    assert cap_digest_line(report("2026-10-30"), _NOW) is None
    assert cap_digest_line(PassReport(cap=30), _NOW) is None


async def test_hitting_the_cap_records_the_day_for_the_digest(tmp_path: Path) -> None:
    _seed(tmp_path, 29)
    await _run(FakeMcp(), FakeGh([_pr()]), tmp_path)
    assert _fired_state(tmp_path)["capped_on"] == _TODAY
    # The next day's fire resets the count but keeps the day the digest has yet to show.
    await _run(FakeMcp(), FakeGh([_pr()]), tmp_path, now=_NOW + timedelta(days=1))
    state = _fired_state(tmp_path)
    assert state["fired"] == 1
    assert state["capped_on"] == _TODAY


def test_a_cap_day_older_than_yesterday_is_dropped_on_load(tmp_path: Path) -> None:
    # PR #512 review (msg-7820 #2): the stale day must not ride along in the state file forever.
    store = DailyCounterStore(tmp_path / "c.json")
    (tmp_path / "c.json").write_text(
        json.dumps({"date_jst": "2026-10-30", "fired": 30, "capped_on": "2026-10-30"}),
        encoding="utf-8",
    )
    counter = store.load(_TODAY)
    assert (counter.fired, counter.capped_on) == (0, None)
    store.save(counter)
    assert _json_file(tmp_path / "c.json")["capped_on"] is None


def test_yesterdays_cap_day_survives_the_date_change(tmp_path: Path) -> None:
    store = DailyCounterStore(tmp_path / "c.json")
    (tmp_path / "c.json").write_text(
        json.dumps({"date_jst": "2026-10-31", "fired": 30, "capped_on": "2026-10-31"}),
        encoding="utf-8",
    )
    counter = store.load(_TODAY)
    assert (counter.fired, counter.capped_on) == (0, "2026-10-31")


async def test_the_cap_day_leaves_the_state_file_two_days_on(tmp_path: Path) -> None:
    _seed(tmp_path, 29)
    await _run(FakeMcp(), FakeGh([_pr()]), tmp_path)
    assert _fired_state(tmp_path)["capped_on"] == _TODAY
    await _run(FakeMcp(), FakeGh([_pr()]), tmp_path, now=_NOW + timedelta(days=2))
    state = _fired_state(tmp_path)
    assert (state["fired"], state["capped_on"]) == (1, None)


def _json_file(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


# ---- the GitHub listing ---------------------------------------------------------------------- #


def _listing_row(number: int, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "number": number,
        "draft": False,
        "head": {"sha": _HEAD},
        "base": {"ref": "develop"},
        "user": {"login": "dependabot[bot]", "type": "Bot"},
        "body": "Thread: T-x",
        "created_at": "2026-10-01T00:00:00Z",
    }
    row.update(over)
    return row


def test_gate_listing_reads_the_fields_1c_decides_on_and_counts_bad_rows() -> None:
    rows = [
        _listing_row(1),
        _listing_row(2, body=None),
        _listing_row(3, base=None),
        _listing_row(4, user=None),
    ]
    client = GitHubClient(
        "tok", transport=httpx.MockTransport(lambda _: httpx.Response(200, json=rows))
    )
    listing = asyncio.run(client.list_open_gate_prs("acme", "widgets"))
    assert listing.examined == 4
    assert listing.unrecognized == 2
    first, second = listing.prs
    assert (first.base_ref, first.author_login, first.author_type, first.body) == (
        "develop",
        "dependabot[bot]",
        "Bot",
        "Thread: T-x",
    )
    assert second.body == ""


def test_gate_listing_failure_is_loud() -> None:
    client = GitHubClient(
        "tok", transport=httpx.MockTransport(lambda _: httpx.Response(500, json={}))
    )
    with pytest.raises(OpenPrListingError):
        asyncio.run(client.list_open_gate_prs("acme", "widgets"))


# ---- project-qualified Thread: / Closes-thread: (msg-8022 / msg-8024 / msg-8025) ---------- #


def test_qualified_thread_line_reads_as_a_project_and_id_pair() -> None:
    link = resolve_thread_link("Thread: spirrow-mindwire/T-n3-route", "spirrow-lexora")
    assert link.noop is None
    assert (link.thread_project, link.thread_id) == ("spirrow-mindwire", "T-n3-route")
    assert link.ids == ("spirrow-mindwire/T-n3-route",)


def test_unqualified_thread_line_is_the_prs_own_project() -> None:
    link = resolve_thread_link("Thread: T-x", "proj")
    assert (link.thread_project, link.thread_id) == (None, "T-x")
    assert resolve_thread_link("Thread: T-x").thread_project is None


def test_qualified_closes_thread_line_reads_as_a_pair() -> None:
    link = resolve_thread_link("Closes-thread: spirrow-mindwire/T-1", "spirrow-lexora")
    assert (link.thread_project, link.thread_id) == ("spirrow-mindwire", "T-1")


def test_same_qualified_id_on_both_lines_is_one_link() -> None:
    body = "Thread: spirrow-mindwire/T-1\nCloses-thread: spirrow-mindwire/T-1"
    link = resolve_thread_link(body, "spirrow-lexora")
    assert (link.thread_project, link.thread_id) == ("spirrow-mindwire", "T-1")


def test_naming_the_prs_own_project_is_the_same_as_leaving_it_out() -> None:
    # msg-8025: the PR's own project, qualified or not, is one link.
    for body in ("Thread: proj/T-1\nCloses-thread: T-1", "Thread: T-1\nCloses-thread: proj/T-1"):
        link = resolve_thread_link(body, "proj")
        assert link.noop is None
        assert (link.thread_project, link.thread_id) == (None, "T-1")


def test_qualified_and_unqualified_in_different_projects_are_ambiguous() -> None:
    # msg-8024: a PR in spirrow-lexora naming spirrow-mindwire/T-1 and a bare T-1 names two threads.
    body = "Thread: spirrow-mindwire/T-1\nCloses-thread: T-1"
    link = resolve_thread_link(body, "spirrow-lexora")
    assert link.noop is AutoGateNoop.AMBIGUOUS
    assert link.ids == ("spirrow-mindwire/T-1", "T-1")


@pytest.mark.parametrize(
    "line",
    ["Closes-thread:", "Closes-thread: soon", "Closes-thread: T-1 and T-2", "Closes-thread: t-1"],
)
def test_closes_thread_line_that_does_not_read_is_unparsed_not_dropped(line: str) -> None:
    link = resolve_thread_link(f"Thread: T-x\n{line}", "proj")
    assert link.noop is AutoGateNoop.THREAD_LINE_UNPARSED
    assert link.unparsed_lines == (line,)


def test_doubly_qualified_id_is_not_read_as_a_bare_id() -> None:
    # Before msg-8022 ``a/b/T-x`` silently became ``T-x`` in the PR's own project.
    link = resolve_thread_link("Thread: a/b/T-x", "proj")
    assert link.noop is AutoGateNoop.THREAD_LINE_UNPARSED


class ProjectMcp:
    """A chatroom keyed by (project, thread id), recording every call."""

    def __init__(self, threads: dict[tuple[str, str], list[dict[str, Any]]]) -> None:
        self.threads = threads
        self.reads: list[tuple[str, str]] = []
        self.posts: list[dict[str, Any]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        key = (arguments["project"], arguments["thread_id"])
        if name == "chatroom_get_thread":
            self.reads.append(key)
            if key not in self.threads:
                raise MagickitMcpError("thread not found")
            return {"messages": self.threads[key], "thread": {"status": "active"}}
        assert name == "chatroom_post_message"
        self.posts.append(arguments)
        return {"msg": {"msg_id": "msg-200"}}


class OneRepoGh(FakeGh):
    """Only ``acme/widgets`` has open PRs; every other target lists none."""

    async def list_open_gate_prs(self, owner: str, repo: str) -> GatePrListing:
        if repo != "widgets":
            return GatePrListing(prs=(), examined=0)
        return await super().list_open_gate_prs(owner, repo)


def _idle() -> list[dict[str, Any]]:
    return [_msg("done\n\nNEXT: none")]


async def _run_cross(
    mcp: ProjectMcp,
    body: str,
    tmp_path: Path,
    *,
    config: AutoGateConfig = _LIVE,
) -> PassReport:
    """``proj`` (the PR) and ``hub`` pass this tick; ``held`` is in ``clones`` but held out."""
    return await run_pass(
        mcp=mcp,
        gh=OneRepoGh([_pr(body=body)]),
        targets=[_TARGET, RepoTarget("hub", "acme", "hub-repo")],
        config=config,
        store=DailyCounterStore(tmp_path / "c.json"),
        review_login=_LOGIN,
        now=_NOW,
        known_projects=frozenset({"proj", "hub", "held"}),
        repo_map=_REPO_MAP,
        roster=_ROSTER,
    )


async def test_own_project_thread_never_reads_another_project(tmp_path: Path) -> None:
    mcp = ProjectMcp({("proj", "T-x"): _idle(), ("hub", "T-x"): _idle()})
    report = await _run_cross(mcp, "Thread: T-x", tmp_path)
    assert mcp.reads == [("proj", "T-x")]
    assert [(p["project"], p["thread_id"]) for p in mcp.posts] == [("proj", "T-x")]
    assert report.posted[0]["thread_id"] == "T-x"


async def test_qualified_thread_in_a_passing_project_is_judged_and_posted_there(
    tmp_path: Path,
) -> None:
    mcp = ProjectMcp({("hub", "T-n3"): _idle()})
    report = await _run_cross(mcp, "Thread: hub/T-n3", tmp_path)
    assert mcp.reads == [("hub", "T-n3")]
    assert [(p["project"], p["thread_id"]) for p in mcp.posts] == [("hub", "T-n3")]
    assert mcp.posts[0]["content"].endswith(f"NEXT: pr-review {_REPO}#7")
    assert report.fired == 1


async def test_qualified_thread_dry_run_reports_the_thread_project(tmp_path: Path) -> None:
    mcp = ProjectMcp({("hub", "T-n3"): _idle()})
    report = await _run_cross(mcp, "Thread: hub/T-n3", tmp_path, config=AutoGateConfig())
    assert mcp.posts == []
    assert report.decisions == [
        {
            "pr_ref": f"{_REPO}#7",
            "result": "would-fire",
            "thread_id": "T-n3",
            "thread_project": "hub",
        }
    ]


async def test_qualified_thread_in_an_unknown_project_is_skipped_unread(tmp_path: Path) -> None:
    mcp = ProjectMcp({})
    report = await _run_cross(mcp, "Thread: nowhere/T-n3", tmp_path)
    assert mcp.reads == []
    assert mcp.posts == []
    assert report.failures == [
        {
            "pr_ref": f"{_REPO}#7",
            "thread_id": "T-n3",
            "reason": "thread-project-unknown: nowhere",
            "thread_project": "nowhere",
        }
    ]


async def test_qualified_thread_in_a_held_project_is_held_and_unread(tmp_path: Path) -> None:
    mcp = ProjectMcp({("held", "T-n3"): _idle()})
    report = await _run_cross(mcp, "Thread: held/T-n3", tmp_path)
    assert mcp.reads == []
    assert mcp.posts == []
    assert report.noops == {"thread-project-held": [f"{_REPO}#7"]}
    assert report.details == [
        {"pr_ref": f"{_REPO}#7", "reason": "thread-project-held", "thread_project": "held"}
    ]


async def test_qualified_thread_not_found_is_unreadable_without_any_fallback(
    tmp_path: Path,
) -> None:
    # The thread exists only in the PR's own project, while the qualified line names ``hub``.
    mcp = ProjectMcp({("proj", "T-n3"): _idle()})
    report = await _run_cross(mcp, "Thread: hub/T-n3", tmp_path)
    assert mcp.reads == [("hub", "T-n3")]
    assert mcp.posts == []
    assert report.failures[0]["reason"].startswith("thread-unreadable:")
    assert report.failures[0]["thread_project"] == "hub"


async def test_unqualified_thread_missing_from_own_project_is_not_searched_for(
    tmp_path: Path,
) -> None:
    mcp = ProjectMcp({("hub", "T-n3"): _idle()})
    report = await _run_cross(mcp, "Thread: T-n3", tmp_path)
    assert mcp.reads == [("proj", "T-n3")]
    assert report.failures[0]["reason"].startswith("thread-unreadable:")


async def test_other_read_errors_in_a_named_project_fail_closed(tmp_path: Path) -> None:
    class Down(ProjectMcp):
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            if name == "chatroom_get_thread":
                self.reads.append((arguments["project"], arguments["thread_id"]))
                raise MagickitMcpError("timeout")
            return await super().call_tool(name, arguments)

    mcp = Down({})
    report = await _run_cross(mcp, "Thread: hub/T-n3", tmp_path)
    assert mcp.reads == [("hub", "T-n3")]
    assert mcp.posts == []
    assert report.failures[0]["reason"] == "thread-unreadable: timeout"


def test_known_projects_is_every_clones_key_held_or_not() -> None:
    sweep = {"clones": {"proj": "C:/a", "held": "C:/b"}}
    assert known_projects(sweep) == frozenset({"proj", "held"})
    assert known_projects({}) == frozenset()
    assert known_projects({"clones": ["proj"]}) == frozenset()


# ---- the PR's project from the shared clones table (msg-8032 §4 / msg-8034 §4) ------------- #


async def _run_shared(
    mcp: ProjectMcp,
    body: str,
    tmp_path: Path,
    *,
    repo_map: RepoProjectMap,
    targets: list[RepoTarget],
) -> tuple[PassReport, FakeGh]:
    gh = OneRepoGh([_pr(body=body)])
    report = await run_pass(
        mcp=mcp,
        gh=gh,
        targets=targets,
        config=_LIVE,
        store=DailyCounterStore(tmp_path / "c.json"),
        review_login=_LOGIN,
        now=_NOW,
        known_projects=frozenset({"proj", "app", "hub"}),
        repo_map=repo_map,
        roster=_ROSTER,
    )
    return report, gh


_SHARED = RepoProjectMap(candidates={repo_key("acme", "widgets"): frozenset({"proj", "app"})})
_SHARED_TARGETS = [RepoTarget("app", "acme", "widgets"), RepoTarget("proj", "acme", "widgets")]


async def test_two_projects_on_one_repo_judge_the_pr_once_and_skip_a_bare_id(
    tmp_path: Path,
) -> None:
    mcp = ProjectMcp({("proj", "T-x"): _idle(), ("app", "T-x"): _idle()})
    report, gh = await _run_shared(
        mcp, "Thread: T-x", tmp_path, repo_map=_SHARED, targets=_SHARED_TARGETS
    )
    assert gh.list_calls == 1
    assert report.examined == 1
    assert mcp.reads == []
    assert mcp.posts == []
    assert report.failures == [
        {
            "pr_ref": f"{_REPO}#7",
            "reason": "pr-project-ambiguous: app, proj",
            "pr_project": "multiple: app, proj",
        }
    ]


async def test_two_projects_on_one_repo_still_fire_a_qualified_id(tmp_path: Path) -> None:
    mcp = ProjectMcp({("proj", "T-x"): _idle()})
    report, _ = await _run_shared(
        mcp, "Thread: proj/T-x", tmp_path, repo_map=_SHARED, targets=_SHARED_TARGETS
    )
    assert mcp.reads == [("proj", "T-x")]
    assert [(p["project"], p["thread_id"]) for p in mcp.posts] == [("proj", "T-x")]
    assert report.fired == 1


_INCOMPLETE = RepoProjectMap(
    candidates={repo_key("acme", "widgets"): frozenset({"proj"})},
    unresolved=frozenset({"app"}),
)


async def test_an_unread_clone_skips_a_bare_id(tmp_path: Path) -> None:
    # msg-8034 §5: app's origin could not be read, so proj is not provably the only candidate.
    mcp = ProjectMcp({("proj", "T-x"): _idle()})
    report, _ = await _run_shared(
        mcp, "Thread: T-x\nCloses-thread: T-x", tmp_path, repo_map=_INCOMPLETE, targets=[_TARGET]
    )
    assert mcp.reads == []
    assert report.failures == [
        {
            "pr_ref": f"{_REPO}#7",
            "reason": "pr-project-incomplete: app",
            "pr_project": "incomplete: app",
        }
    ]


async def test_an_unread_clone_still_fires_a_qualified_id(tmp_path: Path) -> None:
    mcp = ProjectMcp({("proj", "T-x"): _idle()})
    report, _ = await _run_shared(
        mcp, "Thread: proj/T-x", tmp_path, repo_map=_INCOMPLETE, targets=[_TARGET]
    )
    assert [(p["project"], p["thread_id"]) for p in mcp.posts] == [("proj", "T-x")]
    assert report.fired == 1


def test_resolve_targets_reads_the_shared_table() -> None:
    def origin(clone: str) -> str:
        if clone == "C:/bad":
            raise OSError("gone")
        return {"C:/w": "https://github.com/acme/widgets", "C:/gl": "https://gitlab.com/a/b"}[clone]

    table = build_repo_project_map({"proj": "C:/w", "bad": "C:/bad", "gl": "C:/gl"}, origin)
    targets, errors = resolve_targets(table, ["bad", "gl", "missing", "proj"])
    assert targets == [_TARGET]
    assert [e["project"] for e in errors] == ["bad", "gl", "missing"]
    assert errors[0]["error"].startswith("origin unreadable:")
    assert errors[1]["error"] == "origin is not a GitHub remote"
    assert errors[2]["error"] == "no clones entry"


# ---- T-gate-fires-on-review-request: the review-request pass (design v1.1 §C, v1.2 §C-6) ---- #

_RECV = "T-gate-request-widgets-7"
_AUTO_GATE_PAYLOAD = "<!-- mindwire:auto-gate v1 "


def _req_pr(number: int = 7, *, body: str = "Closes #488", **kw: Any) -> GatePr:
    pr = _pr(number, body=body, **kw)
    return dataclasses.replace(pr, requested_logins=(_LOGIN,))


def _ev(event_id: int = 11, *, actor: str = "dany1468", actor_type: str = "User") -> Any:
    return ReviewRequestEvent(
        event_id=event_id,
        requested_login=_LOGIN,
        actor_login=actor,
        actor_type=actor_type,
        created_at=_NOW - timedelta(minutes=5),
    )


class RequestMcp(FakeMcp):
    """FakeMcp plus ``chatroom_open_thread``, and "not found" for an absent receiving thread."""

    def __init__(
        self,
        *args: Any,
        open_race: bool = False,
        registered: set[str] | None = None,
        **kwargs: Any,
    ) -> None:
        super().__init__(*args, **kwargs)
        self.opened: list[dict[str, Any]] = []
        self._open_race = open_race
        #: Magickit's identity registry, as far as ``owner`` is concerned (msg-10373 §2).
        self.registered = registered if registered is not None else {"orchestrator"}

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        thread_id = arguments["thread_id"]
        if name == "chatroom_open_thread":
            owner = arguments["owner"]
            if owner not in self.registered:
                # The envelope magickit returned in production (msg-10251 §2).
                raise MagickitMcpError(
                    "magickit tool returned an error envelope: total=3 keys=['details', "
                    "'error', 'error_type'] error_type='OwnerUnknownError' "
                    f"error=\"owner '{owner}' is not a registered identity\""
                )
            if self._open_race:
                # Someone else opened it a moment ago, with this same request's fire post.
                self._open_race = False
                self.threads[thread_id] = [
                    _msg(arguments["propose_content"], "orchestrator", "msg-0")
                ]
                raise MagickitMcpError(f"Thread {thread_id!r} already exists in project")
            self.opened.append(arguments)
            self.threads[thread_id] = [_msg(arguments["propose_content"], "orchestrator")]
            return {"thread_id": thread_id}
        if (
            name == "chatroom_get_thread"
            and thread_id.startswith("T-gate-request-")
            and thread_id not in self.threads
        ):
            raise MagickitMcpError(f"Thread {thread_id!r} not found in project 'proj'")
        if name == "chatroom_post_message" and thread_id.startswith("T-gate-request-"):
            self.posts.append(arguments)
            self.threads[thread_id].append(_msg(arguments["content"], arguments["author"]))
            return {"msg": {"msg_id": f"msg-{len(self.posts) + 100}"}}
        return await super().call_tool(name, arguments)


def _fires(mcp: RequestMcp) -> int:
    """Fire posts written for review requests: thread opens plus posts into a receiving thread."""
    into = [p for p in mcp.posts if p["thread_id"].startswith("T-gate-request-")]
    return len(mcp.opened) + len(into)


def _notices(gh: FakeGh, number: int = 7) -> list[str]:
    return [c.body for c in gh.comments.get(number, [])]


def _gate_review(at: datetime) -> ReviewInfo:
    return ReviewInfo(
        login=_LOGIN,
        state="COMMENTED",
        commit_id=_HEAD,
        submitted_at=at.isoformat().replace("+00:00", "Z"),
    )


async def test_request_opens_the_receiving_thread_and_fires_once_per_event(
    tmp_path: Path,
) -> None:
    """§C-1 / §C-2: the same event never fires twice; a re-request (new event) fires again."""
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    report = await _run(mcp, gh, tmp_path)
    assert len(mcp.opened) == 1
    opened = mcp.opened[0]
    assert opened["thread_id"] == _RECV
    assert opened["owner"] in mcp.registered  # a registered identity, not the post author
    assert opened["owner"] == RECEIVING_OWNER == orchestrator_module._DEFAULT_OWNER
    assert opened["propose_content"].splitlines()[-1] == f"NEXT: pr-review {_REPO}#7"
    assert '"trigger": "review-request", "event": 11' in opened["propose_content"]
    assert report.fired == 1 and _fired_state(tmp_path)["fired"] == 1
    assert report.noops.get("review-requested") == [f"{_REPO}#7"]  # 1c did not judge it again
    # Next tick, same request still pending: nothing.
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 1
    # The gate's relay settles the thread; a re-request is a new event and fires once more.
    mcp.threads[_RECV].append(_msg("VERDICT\n\nSTOP: done", RELAY_AUTHOR))
    gh.events[7] = [_ev(11), _ev(12)]
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 2
    assert '"event": 12' in mcp.posts[-1]["content"]
    assert _notices(gh) == []


async def test_request_open_with_an_unregistered_owner_fails(tmp_path: Path) -> None:
    """msg-10373 §2 regression: an owner the registry does not know is ``open-failed``."""
    mcp = RequestMcp({}, registered={PR_EVENT_RELAY_AUTHOR})  # only the post author: not ours
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    report = await _run(mcp, gh, tmp_path)
    assert mcp.opened == [] and report.fired == 0
    [failure] = [f for f in report.failures if f.get("trigger") == "review-request"]
    assert failure["reason"].startswith("open-failed:")
    assert "OwnerUnknownError" in failure["reason"]


async def test_request_open_failure_is_noticed_once_then_fires_on_recovery(
    tmp_path: Path,
) -> None:
    """msg-10373 §3 / Einstein: one notice while opening fails, retried every tick; the tick
    the open succeeds fires once, and the same event never fires again."""
    mcp = RequestMcp({}, registered=set())
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    for _ in range(3):
        report = await _run(mcp, gh, tmp_path)
        assert report.fired == 0 and mcp.opened == []
    [notice] = _notices(gh)
    assert "受け皿スレッドを作れなかった" in notice
    assert '"event": 11, "reason": "open-failed"' in notice
    # The registry is fixed: the next tick opens the thread and fires.
    mcp.registered.add(RECEIVING_OWNER)
    report = await _run(mcp, gh, tmp_path)
    assert report.fired == 1 and len(mcp.opened) == 1
    assert mcp.opened[0]["owner"] == RECEIVING_OWNER
    # Still the same pending request: no second fire, no second notice.
    for _ in range(2):
        report = await _run(mcp, gh, tmp_path)
        assert _fires(mcp) == 1  # ``fired`` is the day's running total, so count the posts
        assert report.noops.get("request-already-fired") == [f"{_REPO}#7"]
    assert len(_notices(gh)) == 1


class _UnreadableRecvMcp(RequestMcp):
    """RequestMcp whose receiving-thread read fails while ``down`` (SC-5 THREAD-READ)."""

    ERROR = "magickit timeout talking to internal-host-xyz (Traceback secret-detail)"

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.down = True

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if (
            self.down
            and name == "chatroom_get_thread"
            and arguments["thread_id"].startswith("T-gate-request-")
        ):
            raise MagickitMcpError(self.ERROR)
        return await super().call_tool(name, arguments)


@pytest.mark.parametrize("draft", [False, True], ids=["ready", "draft"])
async def test_unreadable_receiving_thread_is_noticed_once_then_fires(
    tmp_path: Path, draft: bool
) -> None:
    """T-conductor-owns-thread-state-machine msg-14768 (SC-5): a receiving thread that cannot be
    read is told on the PR once per (event, reason), also on a draft (which the stall ledger
    skips); the comment and marker carry the fixed code only; recovery still fires."""
    mcp = _UnreadableRecvMcp({})
    gh = FakeGh([_req_pr(draft=draft)])
    gh.events[7] = [_ev(11)]
    for _ in range(3):
        report = await _run(mcp, gh, tmp_path)
        assert report.fired == 0 and _fires(mcp) == 0
        # the diagnostic skip row is kept, with the read error in it
        assert any(
            str(f.get("reason", "")).startswith("thread-unreadable:") for f in report.failures
        )
    [notice] = _notices(gh)
    assert "受け取りスレッドを読めなかった" in notice
    assert '"event": 11, "reason": "receiving-thread-unreadable"' in notice
    for leaked in ("internal-host-xyz", "secret-detail", "Traceback", "thread-unreadable:"):
        assert leaked not in notice
    # Recovery: the existing notice does not stop the fire.
    mcp.down = False
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 1
    assert len(_notices(gh)) == 1


async def test_unreadable_receiving_thread_notice_is_retried_after_a_failed_post(
    tmp_path: Path,
) -> None:
    """SC-5: a notice that could not be written leaves no marker, so the next tick tries again
    and the digest line is rebuilt each tick meanwhile."""
    mcp = _UnreadableRecvMcp({})
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    gh.comment_post_error = GitHubHTTPError("no", status_code=502)
    for _ in range(2):
        report = await _run(mcp, gh, tmp_path)
        assert report.undeliverable == [f"{_REPO}#7"]
        assert any(
            str(f.get("reason", "")).startswith(
                "notice-undeliverable: 502 (receiving-thread-unreadable)"
            )
            for f in report.failures
        )
    assert _notices(gh) == []
    gh.comment_post_error = None
    await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1


def _parked_receiving_thread(tail: str, *, next_participant: str | None) -> RequestMcp:
    """A receiving thread whose earlier request (event 10) fired and whose tail is ``tail``."""
    fired = request_post(repo=_REPO, number=7, event=_ev(10), thread_refs=()).render()
    head = _msg(tail, "conductor", "msg-3")
    head["next_participant"] = next_participant
    return RequestMcp(
        {
            _RECV: [
                _msg(fired, "orchestrator", "msg-1"),
                _msg("VERDICT\n\nSTOP: done", RELAY_AUTHOR, "msg-2"),
                head,
            ]
        }
    )


async def test_request_behind_a_human_tail_is_noticed_once_then_fires(tmp_path: Path) -> None:
    """T-gate-request-receiving-thread-leftovers §1 (v1.1): a receiving thread parked on
    ``NEXT: human`` tells the PR once (D6); the tick after the tail is cleared, the same
    request fires once, and the notice is not repeated."""
    mcp = _parked_receiving_thread(
        "本文と項目が食い違っています。\n\nNEXT: human", next_participant="human"
    )
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    # Tick 1: one notice, no fire.
    report = await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 0 and report.waits == {}
    [notice] = _notices(gh)
    assert '"event": 11, "reason": "receiving-thread-stopped"' in notice
    assert "確認が終わった時点でレビュー依頼が残っていれば" in notice
    # Tick 2: the same wait is not told again.
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 0 and len(_notices(gh)) == 1
    # Tick 3: the operator settles the tail; the pending request fires once.
    mcp.threads[_RECV].append(_msg("片付けました。\n\nSTOP: done", "Takahito", "msg-4"))
    report = await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 1
    assert '"event": 11' in mcp.posts[-1]["content"]
    # Tick 4: fired already; nothing more, notices still one.
    report = await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 1
    assert report.noops.get("request-already-fired") == [f"{_REPO}#7"]
    assert len(_notices(gh)) == 1


@pytest.mark.parametrize(
    ("tail", "next_participant"),
    [
        ("異常を検知しました。\n\nNEXT: human", None),  # the body only
        (f"gate を回しています。\n\nNEXT: pr-review {_REPO}#7", "human"),  # the field only
    ],
)
async def test_human_tail_by_body_or_field_alone_is_noticed(
    tmp_path: Path, tail: str, next_participant: str | None
) -> None:
    """v1.1 §1 (advisory 4): body and field disagreeing lean to the side a person must see."""
    mcp = _parked_receiving_thread(tail, next_participant=next_participant)
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 0
    [notice] = _notices(gh)
    assert '"reason": "receiving-thread-stopped"' in notice


@pytest.mark.parametrize(
    ("tail", "noticed"),
    [
        # An earlier human handoff superseded by the gate: the gate is running, so silence.
        (
            f"異常を検知しました。\n\nNEXT: human\n\n再開します。\n\nNEXT: pr-review {_REPO}#7",
            False,
        ),
        # The reverse: the last line hands to a person, so the stop is noticed.
        (
            f"gate を回しています。\n\nNEXT: pr-review {_REPO}#7\n\n異常です。\n\nNEXT: human",
            True,
        ),
    ],
)
async def test_only_the_last_next_line_of_the_body_decides_a_human_tail(
    tmp_path: Path, tail: str, noticed: bool
) -> None:
    """PR #739 gate round 1: a historical ``NEXT: human`` does not count, only the last line."""
    mcp = _parked_receiving_thread(tail, next_participant=None)
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    report = await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 0
    if noticed:
        [notice] = _notices(gh)
        assert '"reason": "receiving-thread-stopped"' in notice
    else:
        assert _notices(gh) == []
        assert report.waits == {WAIT_QUEUED_BEHIND: [f"{_REPO}#7"]}


async def test_request_behind_a_running_gate_waits_silently(tmp_path: Path) -> None:
    """v1.1 §1: a tail handed to ``pr-review`` (the gate is running) waits with no notice."""
    mcp = _parked_receiving_thread(f"gate\n\nNEXT: pr-review {_REPO}#7", next_participant=None)
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    report = await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 0 and _notices(gh) == []
    assert report.waits == {WAIT_QUEUED_BEHIND: [f"{_REPO}#7"]}


async def test_request_ignores_a_changed_thread_line(tmp_path: Path) -> None:
    """§C-3 (Obj-1-1): the receiving thread does not move with the body's ``Thread:`` line."""
    mcp = RequestMcp({"T-a": [_msg("NEXT: none")], "T-b": [_msg("NEXT: none")]})
    gh = FakeGh([_req_pr(body="Thread: T-a")])
    gh.events[7] = [_ev(11)]
    await _run(mcp, gh, tmp_path)
    assert "T-a" in mcp.opened[0]["propose_content"]  # copied for the reader only
    gh.prs = [_req_pr(body="Thread: T-b")]
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 1
    assert mcp.threads["T-a"] == [_msg("NEXT: none")]
    assert mcp.threads["T-b"] == [_msg("NEXT: none")]


async def test_open_race_rereads_and_does_not_fire_twice(tmp_path: Path) -> None:
    """§C-4: "already exists" re-reads; the racing opener's marker for this event is a noop."""
    mcp = RequestMcp({}, open_race=True)
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    report = await _run(mcp, gh, tmp_path)
    assert mcp.opened == [] and mcp.posts == []
    assert report.noops.get("request-already-fired") == [f"{_REPO}#7"]
    assert report.fired == 0


async def test_requests_go_first_and_share_the_cap_and_slots(tmp_path: Path) -> None:
    """§C-5: one budget for both triggers; requests first; the cap is noticed exactly once."""
    _seed(tmp_path, 28)
    prs = [_pr(1, body="Thread: T-1"), _pr(2, body="Thread: T-2")] + [
        _req_pr(n) for n in (8, 9, 10)
    ]
    mcp = RequestMcp({"T-1": [_msg("NEXT: none")], "T-2": [_msg("NEXT: none")]})
    gh = FakeGh(prs)
    for n in (8, 9, 10):
        gh.events[n] = [_ev(100 + n)]
    report = await _run(mcp, gh, tmp_path)
    # Two left today: both go to the requests, 1c gets none.
    assert [row["pr_ref"] for row in report.posted] == [f"{_REPO}#8", f"{_REPO}#9"]
    assert report.fired == 30 and report.capped_on == _TODAY
    assert mcp.threads["T-1"] == [_msg("NEXT: none")]
    assert len(_notices(gh, 10)) == 1 and "cap" in _notices(gh, 10)[0]
    await _run(mcp, gh, tmp_path)  # capped day: still told once, not twice
    assert len(_notices(gh, 10)) == 1
    assert _notices(gh, 8) == [] and _notices(gh, 9) == []


async def test_tick_slots_wait_silently(tmp_path: Path) -> None:
    """Slots for this tick ran out (not the day's cap): the request waits, no notice."""
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr(n) for n in (1, 2, 3, 4)])
    for n in (1, 2, 3, 4):
        gh.events[n] = [_ev(n)]
    report = await _run(mcp, gh, tmp_path)
    assert report.fired == 3
    assert report.waits == {"tick-slots": [f"{_REPO}#4"]}
    assert _notices(gh, 4) == []
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 4


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (GateRequestReadError("503", transient=True, code="transient"), "timeline-transient"),
        (GateRequestReadError("403", transient=False, code="http-403"), "timeline-http-403"),
        (GateRequestReadError("404", transient=False, code="http-404"), "timeline-http-404"),
    ],
)
async def test_timeline_failure_is_noticed_once_and_retried(
    tmp_path: Path, error: Exception, reason: str
) -> None:
    """§C-6 a / b: one notice on the first tick, none after, retried, fired on recovery."""
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr()])
    gh.timeline_error = error
    for _ in range(3):
        await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1
    assert f'"reason": "{reason}"' in _notices(gh)[0] and '"event": null' in _notices(gh)[0]
    assert gh.timeline_calls == 3
    gh.timeline_error = None
    gh.events[7] = [_ev(11)]
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 1


async def test_missing_request_event_is_noticed_once(tmp_path: Path) -> None:
    """§C-6 c."""
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr()])
    await _run(mcp, gh, tmp_path)
    await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1 and "request-event-missing" in _notices(gh)[0]
    assert _fires(mcp) == 0


async def test_null_event_window_restarts_after_a_gate_review(tmp_path: Path) -> None:
    """§C-6 d / e: a review by the gate login closes the window; unread reviews do not."""
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr()])
    gh.timeline_error = GateRequestReadError("503", transient=True, code="transient")
    await _run(mcp, gh, tmp_path)
    # e: the review list unread -> the whole PR -> no second notice.
    gh.review_error = RuntimeError("reviews down")
    await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1
    # d: a gate review after the notice -> the same failure is a new incident.
    gh.review_error = None
    gh.reviews = [_gate_review(_NOW + timedelta(minutes=1))]
    gh.comment_clock = _NOW + timedelta(minutes=2)
    await _run(mcp, gh, tmp_path)
    await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 2


async def test_undeliverable_notice_is_recorded_and_digested(tmp_path: Path) -> None:
    """§C-6 f."""
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr(body="Gate: hold")])
    gh.events[7] = [_ev(11)]
    gh.comment_post_error = GitHubHTTPError("no", status_code=403)
    report = await _run(mcp, gh, tmp_path)
    assert report.undeliverable == [f"{_REPO}#7"]
    assert any(
        str(f.get("reason", "")).startswith("notice-undeliverable: 403") for f in report.failures
    )
    line = undeliverable_digest_line(report.undeliverable)
    assert line is not None and f"{_REPO}#7" in line and "1 件" in line
    assert undeliverable_digest_line([]) is None


@pytest.mark.parametrize(
    ("pr_kwargs", "event_kwargs", "reason"),
    [
        ({}, {"actor": "renovate[bot]"}, "requester-bot"),
        ({}, {"actor": "ci", "actor_type": "Bot"}, "requester-bot"),
        ({}, {"actor": _LOGIN}, "requester-bot"),
        ({"body": "Gate: hold"}, {}, "hold"),
    ],
)
async def test_m1_m2_notice_and_do_not_fire(
    tmp_path: Path, pr_kwargs: dict[str, Any], event_kwargs: dict[str, Any], reason: str
) -> None:
    """§C-7: M1 and M2."""
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr(**pr_kwargs)])
    gh.events[7] = [_ev(11, **event_kwargs)]
    await _run(mcp, gh, tmp_path)
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 0
    assert len(_notices(gh)) == 1 and f'"reason": "{reason}"' in _notices(gh)[0]


async def test_m3_draft_stacked_and_bot_author_still_fire(tmp_path: Path) -> None:
    """§C-7: M3 is not read for a request."""
    mcp = RequestMcp({})
    pr = _req_pr(draft=True, base="feature/x", login="dependabot[bot]", user_type="Bot")
    gh = FakeGh([pr])
    gh.events[7] = [_ev(11)]
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 1


async def test_after_a_request_fire_1c_skips_and_then_sees_the_verdict(tmp_path: Path) -> None:
    """§C-8: while requested, 1c skips (review-requested); after the review, already-gated."""
    mcp = RequestMcp({"T-x": [_msg("done\n\nNEXT: none")]})
    gh = FakeGh([_req_pr(body="Thread: T-x")])
    gh.events[7] = [_ev(11)]
    report = await _run(mcp, gh, tmp_path)
    assert report.noops["review-requested"] == [f"{_REPO}#7"]
    assert mcp.threads["T-x"] == [_msg("done\n\nNEXT: none")]
    # The gate reviews the head: GitHub drops the request, and 1c reads the verdict.
    gh.prs = [_pr(7, body="Thread: T-x")]
    gh.reviews = [_gate_review(_NOW)]
    report = await _run(mcp, gh, tmp_path)
    assert report.noops["already-gated"] == [f"{_REPO}#7"]
    assert mcp.threads["T-x"] == [_msg("done\n\nNEXT: none")]


async def test_resolved_receiving_thread_is_noticed(tmp_path: Path) -> None:
    mcp = RequestMcp(
        {_RECV: [_msg("old\n\nSTOP: done", RELAY_AUTHOR)]}, statuses={_RECV: "resolved"}
    )
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    await _run(mcp, gh, tmp_path)
    assert _fires(mcp) == 0
    assert "receiving-thread-closed" in _notices(gh)[0]


async def test_queued_behind_receiving_thread_waits_silently(tmp_path: Path) -> None:
    """M7: the earlier request's gate is still running in the thread."""
    marker = '<!-- mindwire:auto-gate v1 {"repo": "acme/widgets", "pr": 7, "trigger": "review-request", "event": 10, "requester": "d"} -->'  # noqa: E501
    tail = _msg(f"x\n{marker}\nNEXT: pr-review {_REPO}#7", PR_EVENT_RELAY_AUTHOR)
    mcp = RequestMcp({_RECV: [tail]})
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(10), _ev(11)]
    report = await _run(mcp, gh, tmp_path)
    assert report.waits == {"queued-behind": [f"{_REPO}#7"]}
    assert _fires(mcp) == 0 and _notices(gh) == []


async def test_dry_run_judges_requests_and_writes_nothing(tmp_path: Path) -> None:
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr(7), _req_pr(8, body="Gate: hold")])
    gh.events[7] = [_ev(11)]
    gh.events[8] = [_ev(12)]
    report = await _run(mcp, gh, tmp_path, config=AutoGateConfig(live=False))
    rows = {(r["pr_ref"], r["result"]) for r in report.decisions if r.get("trigger")}
    assert rows == {(f"{_REPO}#7", "would-fire"), (f"{_REPO}#8", "would-notice")}
    assert _fires(mcp) == 0 and gh.comments == {}


async def test_unresolved_project_waits_an_hour_then_notices(tmp_path: Path) -> None:
    mcp = RequestMcp({})
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    incomplete = RepoProjectMap(candidates={}, unresolved=frozenset({"proj"}))

    async def run(now: datetime) -> PassReport:
        return await run_pass(
            mcp=mcp,
            gh=gh,
            targets=[_TARGET],
            config=_LIVE,
            store=DailyCounterStore(tmp_path / "state" / "auto-gate-daily.json"),
            review_login=_LOGIN,
            now=now,
            known_projects={"proj"},
            repo_map=incomplete,
            roster=_ROSTER,
        )

    report = await run(_NOW)
    assert report.waits == {"pr-project-incomplete-waiting": [f"{_REPO}#7"]}
    assert _notices(gh) == []
    await run(_NOW + timedelta(hours=2))
    assert len(_notices(gh)) == 1 and "pr-project-incomplete" in _notices(gh)[0]
    assert _fires(mcp) == 0


# ---- SC-5 (T-conductor-owns-thread-state-machine msg-14773): 1c read skips told on the PR ---- #


class _CountingGh(FakeGh):
    """FakeGh that counts the notice path's comment reads."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self.comment_reads = 0

    async def list_issue_comments(self, pr: PrRef) -> list[IssueCommentInfo]:
        self.comment_reads += 1
        return await super().list_issue_comments(pr)


_SECRET = "internal-host-xyz Traceback secret-detail"


@pytest.mark.parametrize("which", ["6-READ", "8-READ"])
async def test_auto_gate_read_skip_is_noticed_once_per_window(tmp_path: Path, which: str) -> None:
    """Three failing ticks and a push in between: one comment with the fixed code only, the
    skip row kept; on recovery the PR fires. For 8-READ the notice's own review read fails too
    (window = whole PR), and it still stays at one."""
    if which == "6-READ":
        mcp = FakeMcp({})
        gh = _CountingGh([_pr()])
        code = "chatroom-thread-unreadable"
    else:
        mcp = FakeMcp()
        gh = _CountingGh([_pr()], review_error=RuntimeError(_SECRET))
        code = "reviews-unreadable"
    for tick in range(3):
        if tick == 2:
            gh.prs = [_pr(head="pushed-again")]
        report = await _run(mcp, gh, tmp_path)
        assert mcp.posts == []
        assert report.failures and report.failures[0]["reason"].startswith(
            "thread-unreadable" if which == "6-READ" else "gh-error"
        )
    [notice] = _notices(gh)
    assert f'"event": null, "reason": "{code}"' in notice
    assert "gate はまだ起動していません" in notice
    for leaked in ("internal-host-xyz", "secret-detail", "Traceback", "gh-error", "no such"):
        assert leaked not in notice
    # One comment-list read per failing tick: the notice path's API cost (msg-14773 adv.3).
    assert gh.comment_reads == 3
    # ...and one review-list read per failing tick on top of the judgement's own (8-READ: 1).
    assert gh.review_calls == (3 if which == "6-READ" else 6)
    # Recovery fires and adds no comment.
    if which == "6-READ":
        mcp.threads["T-x"] = [_msg("done\n\nNEXT: none")]
    else:
        gh.review_error = None
    await _run(mcp, gh, tmp_path)
    assert len(mcp.posts) == 1
    assert len(_notices(gh)) == 1


@pytest.mark.parametrize("which", ["6-READ", "8-READ"])
async def test_auto_gate_read_skip_notice_is_retried_and_digested(
    tmp_path: Path, which: str
) -> None:
    """A notice that cannot be written leaves no marker: each tick tries again and lands in the
    same ``undeliverable`` list the digest's notice line is built from."""
    if which == "6-READ":
        mcp, gh = FakeMcp({}), FakeGh([_pr()])
    else:
        mcp, gh = FakeMcp(), FakeGh([_pr()], review_error=RuntimeError("503"))
    gh.comment_post_error = GitHubHTTPError("no", status_code=502)
    for _ in range(2):
        report = await _run(mcp, gh, tmp_path)
        assert report.undeliverable == [f"{_REPO}#7"]
        row = next(f for f in report.failures if f.get("failure") == "notice")
        assert row["trigger"] == "auto-gate"
        assert row["reason"].startswith("notice-undeliverable: 502 (")
        line = undeliverable_digest_line(report.undeliverable)
        assert line is not None and f"{_REPO}#7" in line
    assert _notices(gh) == []
    gh.comment_post_error = None
    await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1


async def test_both_passes_undeliverable_in_one_tick_share_the_digest_line(
    tmp_path: Path,
) -> None:
    """msg-14774 adv.2: a request-pass notice and a 1c notice failing in the same tick are both
    in the one ``undeliverable`` list, so the digest line names both PRs."""
    mcp = _UnreadableRecvMcp({})  # receiving threads unreadable; T-x absent -> 6-READ
    gh = FakeGh([_req_pr(7), _pr(8)])
    gh.events[7] = [_ev(11)]
    gh.comment_post_error = GitHubHTTPError("no", status_code=502)
    report = await _run(mcp, gh, tmp_path)
    assert sorted(report.undeliverable) == [f"{_REPO}#7", f"{_REPO}#8"]
    line = undeliverable_digest_line(report.undeliverable)
    assert line is not None and "2 件" in line
    assert f"{_REPO}#7" in line and f"{_REPO}#8" in line


@pytest.mark.parametrize("which", ["6-READ", "8-READ"])
async def test_dry_run_read_skip_adds_no_notice_reads_or_writes(tmp_path: Path, which: str) -> None:
    """msg-14774 adv.3: dry-run keeps the judgement's own reads and adds none for the notice."""
    if which == "6-READ":
        mcp, gh = FakeMcp({}), _CountingGh([_pr()])
    else:
        mcp, gh = FakeMcp(), _CountingGh([_pr()], review_error=RuntimeError("503"))
    report = await _run(mcp, gh, tmp_path, config=AutoGateConfig())
    assert report.failures
    assert gh.comment_reads == 0 and _notices(gh) == []
    assert gh.review_calls == (0 if which == "6-READ" else 1)


async def test_old_marker_with_reviews_unread_goes_to_the_digest_each_tick(
    tmp_path: Path,
) -> None:
    """msg-14777 Obj-1 / msg-14778: 8-READ commented, reviews recover and the gate reviews, then
    8-READ again with the review list unread. The old comment cannot stand for the new incident:
    no second comment, but ``notice-window-unknown`` in ``undeliverable`` and the digest line,
    on every tick while it lasts."""
    mcp = FakeMcp()
    gh = FakeGh([_pr()], review_error=RuntimeError("503"))
    await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1
    gh.review_error = None
    gh.reviews = [_gate_review(_NOW + timedelta(minutes=1))]
    gh.prs = [_pr(head="after-review")]
    gh.comment_clock = _NOW + timedelta(minutes=2)
    gh.review_error = RuntimeError("503 again")
    for _ in range(2):
        report = await _run(mcp, gh, tmp_path)
        assert report.undeliverable == [f"{_REPO}#7"]
        row = next(f for f in report.failures if f.get("failure") == "notice")
        assert row["reason"] == "notice-undeliverable: notice-window-unknown (reviews-unreadable)"
        assert "503" not in row["reason"]
        assert "notice-already-posted" not in report.noops
        line = undeliverable_digest_line(report.undeliverable)
        assert line is not None and f"{_REPO}#7" in line and "確認できない" in line
    assert len(_notices(gh)) == 1


async def test_old_marker_inside_a_read_window_stays_suppressed(tmp_path: Path) -> None:
    """The review list reads and the old comment is after the gate's last review: suppressed as
    before, no digest line."""
    mcp = FakeMcp({})  # 6-READ, reviews readable
    gh = FakeGh([_pr()])
    gh.reviews = [_gate_review(_NOW - timedelta(hours=1))]
    for _ in range(2):
        report = await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1
    assert report.undeliverable == []
    assert report.noops.get("notice-already-posted") == [f"{_REPO}#7"]


async def test_old_marker_with_no_gate_review_yet_stays_suppressed(tmp_path: Path) -> None:
    """msg-14779 adv.1: a review list that reads but holds no gate review also gives the whole
    PR as window; that is not "unknown", so the old comment still suppresses and no digest line."""
    mcp = FakeMcp({})
    gh = FakeGh([_pr()])  # reviews read fine, none by the gate login
    for _ in range(2):
        report = await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1
    assert report.undeliverable == []
    assert report.noops.get("notice-already-posted") == [f"{_REPO}#7"]


async def test_request_notice_for_a_new_event_is_not_held_by_an_old_events_marker(
    tmp_path: Path,
) -> None:
    """msg-14779 adv.2: the match stays per (event, reason). With reviews unread, the same
    event's marker sends the PR to the digest; another event's marker does not match, so the
    new request gets its own comment."""
    mcp = _UnreadableRecvMcp({})
    gh = FakeGh([_req_pr()])
    gh.events[7] = [_ev(11)]
    await _run(mcp, gh, tmp_path)
    assert len(_notices(gh)) == 1
    gh.review_error = RuntimeError("503")
    report = await _run(mcp, gh, tmp_path)  # same event 11, window unknown
    assert report.undeliverable == [f"{_REPO}#7"]
    assert len(_notices(gh)) == 1
    gh.events[7] = [_ev(11), _ev(12)]  # a new request
    report = await _run(mcp, gh, tmp_path)
    assert report.undeliverable == []
    assert len(_notices(gh)) == 2
    assert '"event": 12, "reason": "receiving-thread-unreadable"' in _notices(gh)[1]
