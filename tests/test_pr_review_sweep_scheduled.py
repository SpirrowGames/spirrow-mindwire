"""Scheduled PR-review sweep: list everything, classify everything, close only passes.

T-pr-review-threads-outlive-their-prs msg-11654, msg-11660 §1-§2, msg-11684 (ruling A),
msg-11703 §1-§2.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from typing import Any

import pytest

from spirrow_mindwire.conductor import gate_records
from spirrow_mindwire.github.client import (
    GitHubHTTPError,
    PrRef,
    PrResolution,
    PrState,
    ReviewInfo,
)
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.pr_review_sweep.allowlist import EntryClass, EntryResult
from spirrow_mindwire.pr_review_sweep.phase1 import LedgerRow, Phase1Class
from spirrow_mindwire.pr_review_sweep.phase2 import (
    AttemptRecord,
    Phase2Report,
    Phase2Settings,
    close_summary,
    report_to_json,
)
from spirrow_mindwire.pr_review_sweep.scheduled import (
    RECEIVING_THREAD_PREFIX,
    IncompleteListingError,
    ScheduledInputs,
    exclude_foreign,
    list_threads_strict,
    repo_key,
    run_scheduled_tick,
    stop_reasons,
)

_NOW = datetime(2026, 12, 9, 12, 0, tzinfo=UTC)
_CLOSED_AT = datetime(2026, 12, 7, tzinfo=UTC)
_MW = "spirrow-mindwire"
_MK = "spirrow-magickit"
_LX = "spirrow-lexora"
_DESIGN = "T-pr-review-threads-outlive-their-prs"
#: The configured repositories every test runs with unless it says otherwise.
_REPOS = frozenset(repo_key("SpirrowGames", r) for r in (_MW, _MK, _LX))


def _head(repo: str, n: int) -> str:
    return hashlib.sha1(f"{repo}#{n}".encode()).hexdigest()


def _verdict(head: str, event: str = "APPROVE", role: str | None = "naysayer") -> dict[str, Any]:
    return {
        "msg_id": "msg-v",
        "author": "naysayer-pr-review",
        "role": role,
        "content": f"ok\n<!-- mindwire:verdict head_sha={head} event={event} -->",
    }


def _title(repo: str, n: int) -> str:
    return f"PR review (develop→main) — SpirrowGames/{repo}#{n}"


def _tid(repo: str, n: int) -> str:
    return f"T-pr-review-{repo}-{n}"


class _Chat:
    def __init__(self) -> None:
        self.threads: dict[tuple[str, str], dict[str, Any]] = {}
        self.order: dict[str, list[str]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.list_fails: set[str] = set()
        #: project -> listing ``total`` reported larger than what is returned.
        self.short_total: dict[str, int] = {}
        self.read_fails: set[str] = set()
        self.incomplete: set[str] = set()
        #: thread_id -> 1-based full read before which a REQUEST_CHANGES is appended.
        self.request_changes_on_read: dict[str, int] = {}
        self.reads: dict[str, int] = {}

    def add(
        self,
        project: str,
        thread_id: str,
        title: str,
        *,
        head: str | None = None,
        tags: list[str] | None = None,
        status: str = "active",
        role: str | None = "naysayer",
    ) -> None:
        messages: list[dict[str, Any]] = [
            {"msg_id": "m0", "author": "orchestrator", "content": "open"}
        ]
        if head is not None:
            messages.append(_verdict(head, role=role))
        self.threads[(project, thread_id)] = {
            "thread": {
                "thread_id": thread_id,
                "title": title,
                "tags": ["pr-review", "naysayer", "stage3"] if tags is None else tags,
                "status": status,
            },
            "messages": messages,
        }
        self.order.setdefault(project, []).append(thread_id)

    @property
    def closes(self) -> list[str]:
        return [a["thread_id"] for n, a in self.calls if n == "chatroom_close_thread"]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        project = arguments["project"]
        if name == "chatroom_list_threads":
            if project in self.list_fails:
                raise MagickitMcpError("list failed")
            ids = self.order.get(project, [])
            offset, limit = arguments["offset"], arguments["limit"]
            items = [
                {
                    "thread_id": tid,
                    "status": self.threads[(project, tid)]["thread"]["status"],
                }
                for tid in ids[offset : offset + limit]
            ]
            return {"items": items, "total": self.short_total.get(project, len(ids))}
        key = (project, arguments["thread_id"])
        tid = arguments["thread_id"]
        if name == "chatroom_close_thread":
            self.threads[key]["thread"]["status"] = "resolved"
            return {"ok": True}
        if name == "chatroom_get_thread":
            if arguments.get("mode") == "full":
                self.reads[tid] = self.reads.get(tid, 0) + 1
                if tid in self.read_fails:
                    raise MagickitMcpError("read failed")
                if self.request_changes_on_read.get(tid) == self.reads[tid]:
                    head = self.threads[key]["messages"][-1]["content"].split("head_sha=")[1][:40]
                    self.threads[key]["messages"].append(_verdict(head, "REQUEST_CHANGES"))
            t = self.threads[key]
            count = len(t["messages"]) + (1 if tid in self.incomplete else 0)
            thread = dict(t["thread"]) | {"msg_count": count}
            return {"thread": thread, "messages": list(t["messages"])}
        raise AssertionError(name)


class _GitHub:
    def __init__(self) -> None:
        self.prs: dict[tuple[str, int], PrState] = {}
        self.reviews: dict[tuple[str, int], list[ReviewInfo]] = {}
        self.review_fails: set[tuple[str, int]] = set()

    def merged(self, repo: str, n: int, *, approved: bool = True) -> str:
        head = _head(repo, n)
        self.prs[(repo, n)] = PrState(
            ref=PrRef("SpirrowGames", repo, n),
            resolution=PrResolution.CLOSED,
            closed_at=_CLOSED_AT,
            merged=True,
            head_sha=head,
        )
        state = "APPROVED" if approved else "COMMENTED"
        self.reviews[(repo, n)] = [ReviewInfo("gate", state, head, "2026-12-07T00:00:00Z")]
        return head

    def set(self, repo: str, n: int, state: PrState) -> None:
        self.prs[(repo, n)] = state

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        return self.prs.get(
            (pr.repo, pr.number), PrState(ref=pr, resolution=PrResolution.NOT_FOUND)
        )

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        if (pr.repo, pr.number) in self.review_fails:
            raise GitHubHTTPError("boom")
        return self.reviews.get((pr.repo, pr.number), [])


def _pass(chat: _Chat, gh: _GitHub, project: str, repo: str, n: int) -> str:
    head = gh.merged(repo, n)
    chat.add(project, _tid(repo, n), _title(repo, n), head=head)
    return _tid(repo, n)


def _tick(
    chat: _Chat,
    gh: _GitHub,
    projects: tuple[str, ...] = (_MW,),
    *,
    enabled: bool = True,
    design: frozenset[tuple[str, str]] = frozenset(),
    state: dict[Any, AttemptRecord] | None = None,
    max_attempts: int = 10,
    repos: frozenset[tuple[str, str]] = _REPOS,
) -> Any:
    settings = Phase2Settings(enabled=enabled, max_attempts=max_attempts, run_id="run-1")
    return asyncio.run(
        run_scheduled_tick(
            chat,
            chat if enabled else None,
            gh,
            ScheduledInputs(projects, design, repos=repos),
            state or {},
            _NOW,
            settings,
        )
    )


def _classes(report: Any) -> dict[str, str]:
    return {e["thread_id"]: e["class"] for e in report.preclassified}


# --- the scope and the listing ----------------------------------------------------------


def test_receiving_prefix_matches_the_conductor() -> None:
    assert RECEIVING_THREAD_PREFIX == gate_records.RECEIVING_THREAD_PREFIX


def test_passing_ledger_closes_with_run_id_and_merged_head_in_the_close() -> None:
    chat, gh = _Chat(), _GitHub()
    tid = _pass(chat, gh, _MW, _MW, 1)
    report = _tick(chat, gh)
    assert chat.closes == [tid]
    body = next(a for n, a in chat.calls if n == "chatroom_close_thread")["summary_content"]
    assert "run_id: run-1" in body
    assert f"merged_head: {_head(_MW, 1)}" in body
    assert report.aborted is None
    assert stop_reasons(report) == []


def test_close_summary_without_run_id_has_no_run_lines() -> None:
    row = LedgerRow(
        _tid(_MW, 1),
        _MW,
        Phase1Class.TERMINAL_MERGED,
        "pr-merged",
        "active",
        f"SpirrowGames/{_MW}#1",
        _CLOSED_AT,
        None,
        _head(_MW, 1),
    )
    assert "run_id" not in close_summary(row)
    assert close_summary(row, "r").endswith(f"run_id: r\nmerged_head: {_head(_MW, 1)}")


def test_other_threads_and_finished_ledgers_are_out_of_scope() -> None:
    chat, gh = _Chat(), _GitHub()
    tid = _pass(chat, gh, _MW, _MW, 1)
    chat.add(_MW, "T-some-design", "design talk", tags=["design"])
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2), status="resolved")
    report = _tick(chat, gh)
    assert chat.closes == [tid]
    assert set(_classes(report)) == {tid}


def test_incomplete_listing_of_one_project_means_zero_closes() -> None:
    chat, gh = _Chat(), _GitHub()
    _pass(chat, gh, _MW, _MW, 1)
    _pass(chat, gh, _MK, _MK, 2)
    chat.short_total[_MK] = 5
    report = _tick(chat, gh, (_MW, _MK))
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[0] == _MK
    assert stop_reasons(report)


def test_failed_listing_means_zero_closes_across_projects() -> None:
    chat, gh = _Chat(), _GitHub()
    _pass(chat, gh, _MW, _MW, 1)
    chat.list_fails.add(_LX)
    report = _tick(chat, gh, (_MW, _LX))
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[0] == _LX


@pytest.mark.parametrize(
    "page",
    [None, [], {"items": []}, {"items": "x", "total": 1}, {"items": [1], "total": 1}],
)
def test_strict_listing_rejects_malformed_pages(page: Any) -> None:
    class _M:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            return page

    with pytest.raises(IncompleteListingError):
        asyncio.run(list_threads_strict(_M(), _MW))


def test_strict_listing_pages_through_to_total() -> None:
    chat = _Chat()
    for n in range(450):
        chat.add(_MW, f"T-x-{n}", "x", tags=[])
    assert len(asyncio.run(list_threads_strict(chat, _MW))) == 450


# --- ruling A: non-passing but known classes are reported, passes close -----------------


def test_known_non_pass_classes_are_reported_and_never_closed() -> None:
    chat, gh = _Chat(), _GitHub()
    ok = _pass(chat, gh, _MW, _MW, 1)
    gh.merged(_MW, 2, approved=False)
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2), head=_head(_MW, 2))  # proof gap
    gh.merged(_MW, 3)
    chat.add(_MW, _tid(_MW, 3), _title(_MW, 3), head=_head(_MW, 3), role=None)  # gate-unverified
    gh.set(
        _MW,
        4,
        PrState(PrRef("SpirrowGames", _MW, 4), PrResolution.CLOSED, _CLOSED_AT, merged=False),
    )
    chat.add(_MW, _tid(_MW, 4), _title(_MW, 4))  # closed-unmerged
    gh.set(_MW, 5, PrState(PrRef("SpirrowGames", _MW, 5), PrResolution.OPEN))
    chat.add(_MW, _tid(_MW, 5), _title(_MW, 5))  # open
    report = _tick(chat, gh)
    assert chat.closes == [ok]
    assert _classes(report) == {
        ok: "pass",
        _tid(_MW, 2): "proof-gap",
        _tid(_MW, 3): "gate-unverified",
        _tid(_MW, 4): "closed-unmerged",
        _tid(_MW, 5): "open",
    }
    assert report.aborted is None
    assert report_to_json(report)["preclassified"] == report.preclassified


# --- fail-closed: anything that cannot be determined means zero closes --------------------


def _with_one_pass() -> tuple[_Chat, _GitHub]:
    chat, gh = _Chat(), _GitHub()
    _pass(chat, gh, _MW, _MW, 1)
    return chat, gh


def test_one_unclassifiable_thread_means_zero_closes() -> None:
    chat, gh = _with_one_pass()
    head = gh.merged(_MW, 2)
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2), head=head)
    chat.read_fails.add(_tid(_MW, 2))
    report = _tick(chat, gh)
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[1] == _tid(_MW, 2)
    assert stop_reasons(report)


@pytest.mark.parametrize(
    "resolution",
    [PrResolution.UNRESOLVABLE, PrResolution.NOT_FOUND],
)
def test_pr_state_unknown_or_missing_means_zero_closes(resolution: PrResolution) -> None:
    chat, gh = _with_one_pass()
    if resolution is not PrResolution.NOT_FOUND:
        gh.set(_MW, 2, PrState(PrRef("SpirrowGames", _MW, 2), resolution))
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2))
    report = _tick(chat, gh)
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[1] == _tid(_MW, 2)


@pytest.mark.parametrize("missing", ["closed_at", "head_sha"])
def test_merged_pr_missing_closed_at_or_head_means_zero_closes(missing: str) -> None:
    chat, gh = _with_one_pass()
    gh.set(
        _MW,
        2,
        PrState(
            PrRef("SpirrowGames", _MW, 2),
            PrResolution.CLOSED,
            None if missing == "closed_at" else _CLOSED_AT,
            merged=True,
            head_sha=None if missing == "head_sha" else _head(_MW, 2),
        ),
    )
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2), head=_head(_MW, 2))
    assert _tick(chat, gh).aborted is not None
    assert chat.closes == []


def test_review_read_failure_means_zero_closes() -> None:
    chat, gh = _with_one_pass()
    head = gh.merged(_MW, 2)
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2), head=head)
    gh.review_fails.add((_MW, 2))
    assert _tick(chat, gh).aborted is not None
    assert chat.closes == []


def test_unparseable_verdict_record_means_zero_closes() -> None:
    chat, gh = _with_one_pass()
    gh.merged(_MW, 2)
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2))
    chat.threads[(_MW, _tid(_MW, 2))]["messages"].append(
        {"msg_id": "x", "author": "naysayer-pr-review", "content": "<!-- mindwire:verdict -->"}
    )
    assert _tick(chat, gh).aborted is not None
    assert chat.closes == []


def test_incomplete_thread_read_means_zero_closes() -> None:
    chat, gh = _with_one_pass()
    head = gh.merged(_MW, 2)
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2), head=head)
    chat.incomplete.add(_tid(_MW, 2))
    assert _tick(chat, gh).aborted is not None
    assert chat.closes == []


@pytest.mark.parametrize("status", ["parked", "awaiting_reply", "weird"])
def test_ledger_not_active_means_zero_closes(status: str) -> None:
    chat, gh = _with_one_pass()
    head = gh.merged(_MW, 2)
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2), head=head, status=status)
    assert _tick(chat, gh).aborted is not None
    assert chat.closes == []


def test_disabled_tick_closes_nothing_but_classifies_everything() -> None:
    chat, gh = _with_one_pass()
    report = _tick(chat, gh, enabled=False)
    assert chat.closes == []
    assert [r.thread_id for r in report.would_attempt] == [_tid(_MW, 1)]


# --- msg-11703 §1: cross-repo ledgers, non-ledgers, design threads ------------------------


def test_cross_repo_ledger_is_judged_from_its_title() -> None:
    chat, gh = _Chat(), _GitHub()
    a = _pass(chat, gh, _MK, _MW, 413)  # filed in magickit, PR in mindwire
    b = _pass(chat, gh, _MK, "spirrow-conclair", 19)
    # conclair is a configured repo here (as in the stage 2 table); an unconfigured one is
    # foreign-repo (::test_foreign_repo_ledger_is_never_attempted).
    repos = _REPOS | {repo_key("SpirrowGames", "spirrow-conclair")}
    report = _tick(chat, gh, (_MK,), repos=repos)
    assert sorted(chat.closes) == sorted([a, b])
    assert report.aborted is None


def test_id_and_title_naming_different_prs_means_zero_closes() -> None:
    chat, gh = _with_one_pass()
    head = gh.merged(_MW, 7)
    chat.add(_MW, _tid(_MW, 8), _title(_MW, 7), head=head)
    report = _tick(chat, gh)
    assert chat.closes == []
    assert report.aborted is not None and "id names" in report.aborted[2]


def test_gate_request_thread_is_reported_as_not_a_ledger() -> None:
    chat, gh = _with_one_pass()
    chat.add(_MW, "T-gate-request-spirrow-mindwire-9", _title(_MW, 9))
    report = _tick(chat, gh)
    assert chat.closes == [_tid(_MW, 1)]
    assert _classes(report)["T-gate-request-spirrow-mindwire-9"] == "not-a-ledger"


def test_untagged_prefixed_design_thread_is_reported_as_not_a_ledger() -> None:
    chat, gh = _with_one_pass()
    chat.add(_MW, "T-pr-review-threads-never-close", "design", tags=["design"])
    report = _tick(chat, gh)
    assert chat.closes == [_tid(_MW, 1)]
    assert _classes(report)["T-pr-review-threads-never-close"] == "not-a-ledger"


def test_untagged_thread_whose_read_was_incomplete_means_zero_closes() -> None:
    chat, gh = _with_one_pass()
    chat.add(_MW, "T-pr-review-threads-never-close", "design", tags=["design"])
    chat.incomplete.add("T-pr-review-threads-never-close")
    assert _tick(chat, gh).aborted is not None
    assert chat.closes == []


def test_tagged_thread_without_a_pr_not_on_the_list_means_zero_closes() -> None:
    chat, gh = _with_one_pass()
    chat.add(_MW, _DESIGN, "design talk, no PR here", status="awaiting_reply")
    chat.threads[(_MW, _DESIGN)]["thread"]["status"] = "active"
    assert _tick(chat, gh).aborted is not None
    assert chat.closes == []


def test_listed_design_thread_is_skipped_and_reported() -> None:
    chat, gh = _with_one_pass()
    chat.add(_MW, _DESIGN, "design talk, no PR here", status="awaiting_reply")
    report = _tick(chat, gh, design=frozenset({(_MW, _DESIGN)}))
    assert chat.closes == [_tid(_MW, 1)]
    assert _classes(report)[_DESIGN] == EntryClass.DESIGN_THREAD.value


def test_listed_design_thread_whose_title_names_a_pr_means_zero_closes() -> None:
    chat, gh = _with_one_pass()
    chat.add(_MW, _DESIGN, _title(_MW, 5))
    report = _tick(chat, gh, design=frozenset({(_MW, _DESIGN)}))
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[1] == _DESIGN


def test_measured_2026_12_09_shape_closes_and_reports() -> None:
    """The 15 threads of msg-11702 (``p1-20261209.json``) plus one passing ledger."""
    chat, gh = _Chat(), _GitHub()
    ok = _pass(chat, gh, _MW, _MW, 1)
    cross = [_tid(_MW, n) for n in (413, 249, 250, 245, 242, 241, 228)]
    cross += [_tid("spirrow-conclair", n) for n in (24, 23, 21, 20, 19)]
    for tid in cross:
        repo, n = tid[len("T-pr-review-") :].rsplit("-", 1)
        gh.set(
            repo,
            int(n),
            PrState(PrRef("SpirrowGames", repo, int(n)), PrResolution.CLOSED, _CLOSED_AT),
        )
        chat.add(_MK, tid, _title(repo, int(n)))
    chat.add(_MW, "T-pr-review-threads-never-close", "design", tags=["design"])
    chat.add(_MW, _DESIGN, "design talk", status="awaiting_reply")
    chat.add(_LX, "T-gate-request-spirrow-lexora-3", _title(_LX, 3))
    report = _tick(chat, gh, (_MW, _MK, _LX), design=frozenset({(_MW, _DESIGN)}))
    assert report.aborted is None
    assert chat.closes == [ok]
    classes = _classes(report)
    assert all(classes[t] == "closed-unmerged" for t in cross)
    assert classes["T-pr-review-threads-never-close"] == "not-a-ledger"
    assert classes[_DESIGN] == "design-thread"
    assert classes["T-gate-request-spirrow-lexora-3"] == "not-a-ledger"


# --- close loop: re-check, cap, latch reasons --------------------------------------------


def test_recheck_finding_a_non_pass_stops_the_tick() -> None:
    chat, gh = _Chat(), _GitHub()
    a = _pass(chat, gh, _MW, _MW, 1)
    b = _pass(chat, gh, _MW, _MW, 2)
    chat.request_changes_on_read[a] = 2
    report = _tick(chat, gh)
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[1] == a
    assert [r.thread_id for r, _ in report.not_reached] == [b]
    assert stop_reasons(report)


def test_cap_limits_closes_per_tick() -> None:
    chat, gh = _Chat(), _GitHub()
    tids = [_pass(chat, gh, _MW, _MW, n) for n in range(1, 13)]
    report = _tick(chat, gh, max_attempts=10)
    assert len(chat.closes) == 10
    assert len(report.not_reached) == 2
    assert set(chat.closes) < set(tids)


def test_stale_retry_records_are_dropped_for_configured_projects_only() -> None:
    chat, gh = _with_one_pass()
    old = AttemptRecord(_NOW, 1, _NOW)
    state = {(_MW, "T-pr-review-gone-1"): old, (_LX, "T-pr-review-elsewhere-1"): old}
    report = _tick(chat, gh, state=state)
    assert (_MW, "T-pr-review-gone-1") not in report.state
    assert report.state[(_LX, "T-pr-review-elsewhere-1")] == old


def test_scheduled_tick_refuses_an_only_setting() -> None:
    chat, gh = _Chat(), _GitHub()
    settings = Phase2Settings(enabled=True, only=frozenset({(_MW, "x")}))
    with pytest.raises(ValueError, match="run_only_tick"):
        asyncio.run(
            run_scheduled_tick(
                chat, chat, gh, ScheduledInputs((_MW,), repos=_REPOS), {}, _NOW, settings
            )
        )


class _CloseThenCrash(_Chat):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "chatroom_close_thread" and len(self.closes) >= 1:
            self.calls.append((name, arguments))
            raise RuntimeError("transport fell over")
        return await super().call_tool(name, arguments)


def test_caller_report_keeps_the_close_made_before_a_crash() -> None:
    chat, gh = _CloseThenCrash(), _GitHub()
    first = _pass(chat, gh, _MW, _MW, 1)
    _pass(chat, gh, _MW, _MW, 2)
    settings = Phase2Settings(enabled=True, max_attempts=10, run_id="run-1")
    report = Phase2Report(settings=settings, now=_NOW, rows=[])
    with pytest.raises(RuntimeError, match="transport fell over"):
        asyncio.run(
            run_scheduled_tick(
                chat, chat, gh, ScheduledInputs((_MW,), repos=_REPOS), {}, _NOW, settings, report
            )
        )
    assert [a.row.thread_id for a in report.closed] == [first]
    assert {e["thread_id"] for e in report.preclassified or []} >= {first}


def test_caller_report_with_other_settings_is_refused() -> None:
    chat, gh = _Chat(), _GitHub()
    settings = Phase2Settings(enabled=False, run_id="run-1")
    other = Phase2Report(settings=Phase2Settings(enabled=False), now=_NOW, rows=[])
    with pytest.raises(ValueError, match="other settings"):
        asyncio.run(
            run_scheduled_tick(
                chat, None, gh, ScheduledInputs((_MW,), repos=_REPOS), {}, _NOW, settings, other
            )
        )


# --- gate round 3 @ 9ceec257 (msg-12169), ruled in msg-12171 ------------------------------


class _ShiftingListing(_Chat):
    """``project``'s listing pages are served from ``pages``, not from the stored threads."""

    def __init__(self, project: str, pages: list[dict[str, Any]]) -> None:
        super().__init__()
        self.shift_project = project
        self.pages = pages

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "chatroom_list_threads" and arguments["project"] == self.shift_project:
            self.calls.append((name, arguments))
            return self.pages.pop(0)
        return await super().call_tool(name, arguments)


def _item(tid: str) -> dict[str, Any]:
    return {"thread_id": tid, "status": "active"}


def test_strict_listing_rejects_a_changed_total() -> None:
    """Objection 1: a later page revising ``total`` is incomplete, even when the count fits."""
    chat = _ShiftingListing(
        _MK,
        [
            {"items": [_item("T-a"), _item("T-b")], "total": 3},
            {"items": [], "total": 2},
        ],
    )
    gh = _GitHub()
    _pass(chat, gh, _MW, _MW, 1)
    with pytest.raises(IncompleteListingError, match="total changed"):
        asyncio.run(list_threads_strict(chat, _MK))
    chat.pages = [
        {"items": [_item("T-a"), _item("T-b")], "total": 3},
        {"items": [], "total": 2},
    ]
    report = _tick(chat, gh, (_MW, _MK))
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[0] == _MK
    assert stop_reasons(report)


def test_strict_listing_rejects_a_repeated_thread_id() -> None:
    """Objection 1: a thread moving between pages shows up twice; another one is missed."""
    pages = [
        {"items": [_item("T-a"), _item("T-b")], "total": 3},
        {"items": [_item("T-a")], "total": 3},
    ]
    chat = _ShiftingListing(_MK, list(pages))
    gh = _GitHub()
    _pass(chat, gh, _MW, _MW, 1)
    with pytest.raises(IncompleteListingError, match="twice"):
        asyncio.run(list_threads_strict(chat, _MK))
    chat.pages = list(pages)
    report = _tick(chat, gh, (_MW, _MK))
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[0] == _MK
    assert stop_reasons(report)


def test_unclassifiable_ledger_keeps_its_retry_record() -> None:
    """Gate round 3 #4: a refused ledger whose read now fails keeps its count and backoff."""
    chat, gh = _with_one_pass()
    head = gh.merged(_MW, 2)
    chat.add(_MW, _tid(_MW, 2), _title(_MW, 2), head=head)
    chat.read_fails.add(_tid(_MW, 2))
    old = AttemptRecord(_NOW, 2, _NOW)
    report = _tick(chat, gh, state={(_MW, _tid(_MW, 2)): old})
    assert chat.closes == []
    assert report.aborted is not None
    assert report.state[(_MW, _tid(_MW, 2))] == old


# --- foreign-repo (msg-12597 S-2, Obj-75-2/75-4) -----------------------------------------

_PRISMIND = "spirrow-prismind"


def test_foreign_repo_ledger_is_never_attempted() -> None:
    # t4: prismind #44 filed in a configured project, its PR in no configured repo. It sorts
    # before the configured pass (lexora < magickit) and the cap is 1, so if it took a slot
    # the configured ledger would not close.
    chat, gh = _Chat(), _GitHub()
    foreign = _pass(chat, gh, _LX, _PRISMIND, 44)
    mine = _pass(chat, gh, _MK, _MK, 1)
    report = _tick(chat, gh, (_LX, _MK), max_attempts=1)
    assert _classes(report)[foreign] == EntryClass.FOREIGN_REPO.value
    assert chat.closes == [mine]
    assert all(a.get("thread_id") != foreign for _, a in chat.calls if "summary_content" in a)
    assert all(a.row.thread_id != foreign for a in report.attempts)
    assert (_LX, foreign) not in report.state
    assert report.aborted is None and stop_reasons(report) == []


def test_foreign_repo_is_counted_and_neither_stops_nor_latches(tmp_path: Any) -> None:
    # t4, through the run record: counted under foreign-repo, no stop, no latch.
    from spirrow_mindwire.pr_review_sweep import scheduled_cli as cli
    from spirrow_mindwire.pr_review_sweep.config import parse_sweep_config

    chat, gh = _Chat(), _GitHub()
    foreign = _pass(chat, gh, _MK, _PRISMIND, 45)
    _pass(chat, gh, _MK, _MK, 2)
    config = parse_sweep_config(
        {
            "schema_version": 1,
            "projects": [{"project": _MK, "owner": "SpirrowGames", "repo": _MK}],
        }
    )

    async def tick(inputs: Any, state: Any, now: Any, settings: Any, report: Any) -> Any:
        return await run_scheduled_tick(chat, None, gh, inputs, state, now, settings, report)

    record, _ = asyncio.run(
        cli.run_once(
            tick,
            config,
            tmp_path,
            requested_enable=False,
            max_attempts=10,
            author="a",
            role="implementer",
            now=lambda: _NOW,
        )
    )
    assert record["not_closed_counts"] == {"foreign-repo": 1, "pass": 1}
    assert {e["thread_id"]: e["class"] for e in record["not_closed"]}[foreign] == "foreign-repo"
    assert record["stopped"] is False and record["stops"] == []
    assert cli.read_latch(tmp_path) is None


def test_unconfigured_owner_is_still_a_stop_not_foreign_repo() -> None:
    # t1: a configured repo name under an owner that is not configured. The existing owner
    # rule (ALLOWED_OWNER) makes it unclassifiable before it can pass, and that is kept: it
    # stops the run rather than being skipped as foreign-repo.
    chat, gh = _with_one_pass()
    head = gh.merged(_MW, 7)
    chat.add(_MW, _tid(_MW, 7), f"PR review — SomeFork/{_MW}#7", head=head)
    report = _tick(chat, gh)
    assert _classes(report)[_tid(_MW, 7)] == EntryClass.UNCLASSIFIABLE.value
    assert report.aborted is not None and chat.closes == []


def test_membership_compares_the_owner_too() -> None:
    # t1, the owner half of the identity: the configured entry has the repo name but another
    # owner, so a SpirrowGames PR of that name is foreign. Case differences do not matter.
    chat, gh = _Chat(), _GitHub()
    tid = _pass(chat, gh, _MW, _MW, 8)
    report = _tick(chat, gh, repos=frozenset({repo_key("OtherOrg", _MW)}))
    assert _classes(report)[tid] == EntryClass.FOREIGN_REPO.value
    assert chat.closes == []
    chat, gh = _Chat(), _GitHub()
    tid = _pass(chat, gh, _MW, _MW, 8)
    report = _tick(chat, gh, repos=frozenset({repo_key("spirrowgames", _MW.upper())}))
    assert _classes(report)[tid] == EntryClass.PASS.value
    assert chat.closes == [tid]


def test_configured_repo_filed_under_another_configured_project_still_passes() -> None:
    # t2: a mindwire ledger filed in magickit (as mindwire #413 is).
    chat, gh = _Chat(), _GitHub()
    tid = _pass(chat, gh, _MK, _MW, 9)
    report = _tick(chat, gh, (_MW, _MK))
    assert _classes(report)[tid] == EntryClass.PASS.value
    assert chat.closes == [tid]


def test_ambiguous_title_with_a_foreign_reference_still_stops() -> None:
    # t3: two PR references, one of them foreign: unclassifiable, the run stops.
    chat, gh = _with_one_pass()
    head = gh.merged(_MW, 10)
    title = f"PR review — SpirrowGames/{_MW}#10 and SpirrowGames/{_PRISMIND}#44"
    chat.add(_MW, _tid(_MW, 10), title, head=head)
    report = _tick(chat, gh)
    assert _classes(report)[_tid(_MW, 10)] == EntryClass.UNCLASSIFIABLE.value
    assert report.aborted is not None and report.aborted[1] == _tid(_MW, 10)
    assert chat.closes == []
    assert stop_reasons(report)


def test_exclude_foreign_leaves_every_other_class_alone() -> None:
    for cls in EntryClass:
        if cls is EntryClass.PASS:
            continue
        entry = EntryResult(_MW, "t", cls, "r", f"SpirrowGames/{_PRISMIND}#1")
        assert exclude_foreign(entry, frozenset()) is entry
    odd = EntryResult(_MW, "t", EntryClass.PASS, "r", None)
    assert exclude_foreign(odd, _REPOS).cls is EntryClass.UNCLASSIFIABLE
