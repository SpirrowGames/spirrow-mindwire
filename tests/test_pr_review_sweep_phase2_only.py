"""``--only`` ticks: title reference resolution, pre-classification, re-check before close.

T-pr-review-threads-outlive-their-prs msg-11506 §5 and msg-11508 §4.
"""

from __future__ import annotations

import asyncio
import hashlib
from datetime import UTC, datetime
from typing import Any

import pytest

from spirrow_mindwire.github.client import (
    GitHubHTTPError,
    PrRef,
    PrResolution,
    PrState,
    ReviewInfo,
)
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.pr_review_sweep.allowlist import (
    EntryClass,
    classify_entry,
    run_only_tick,
    title_refs,
)
from spirrow_mindwire.pr_review_sweep.phase1 import LedgerRow, Phase1Class
from spirrow_mindwire.pr_review_sweep.phase2 import (
    AttemptRecord,
    AttemptResult,
    NotReached,
    Phase2Settings,
    State,
    report_to_json,
)

_NOW = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
_CLOSED_AT = datetime(2026, 12, 7, tzinfo=UTC)
_MW = "spirrow-mindwire"
_MK = "spirrow-magickit"


def _head(repo: str, n: int) -> str:
    return hashlib.sha1(f"{repo}#{n}".encode()).hexdigest()


def _verdict(head: str, event: str = "APPROVE") -> dict[str, Any]:
    return {
        "msg_id": "msg-v",
        "author": "naysayer-pr-review",
        "role": "naysayer",
        "content": f"ok\n<!-- mindwire:verdict head_sha={head} event={event} -->",
    }


class _Chat:
    """Threads keyed by ``(project, thread_id)``; records closes; resolves what it closes."""

    def __init__(self) -> None:
        self.threads: dict[tuple[str, str], dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.reads: dict[str, int] = {}
        #: thread_id -> the 1-based full read of that thread that fails (for re-checks).
        self.break_on_read: dict[str, int] = {}
        #: thread_id -> the 1-based full read before which the gate adds REQUEST_CHANGES.
        self.request_changes_on_read: dict[str, int] = {}

    def add(
        self,
        project: str,
        thread_id: str,
        title: str,
        *,
        head: str | None,
        tags: list[str] | None = None,
        status: str = "active",
    ) -> None:
        messages = [{"msg_id": "m0", "author": "orchestrator", "content": "open"}]
        if head is not None:
            messages.append(_verdict(head))
        self.threads[(project, thread_id)] = {
            "thread": {
                "title": title,
                "tags": ["pr-review", "naysayer", "stage3"] if tags is None else tags,
                "status": status,
            },
            "messages": messages,
        }

    @property
    def closes(self) -> list[str]:
        return [a["thread_id"] for n, a in self.calls if n == "chatroom_close_thread"]

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        key = (arguments["project"], arguments["thread_id"])
        tid = arguments["thread_id"]
        if name == "chatroom_close_thread":
            self.threads[key]["thread"]["status"] = "resolved"
            return {"ok": True}
        if name == "chatroom_get_thread":
            if key not in self.threads:
                raise MagickitMcpError("thread_not_found")
            if arguments.get("mode") == "full":
                self.reads[tid] = self.reads.get(tid, 0) + 1
                if self.break_on_read.get(tid) == self.reads[tid]:
                    raise MagickitMcpError("read failed")
                if self.request_changes_on_read.get(tid) == self.reads[tid]:
                    head = self.threads[key]["messages"][-1]["content"].split("head_sha=")[1][:40]
                    self.threads[key]["messages"].append(_verdict(head, "REQUEST_CHANGES"))
            t = self.threads[key]
            thread = dict(t["thread"]) | {"msg_count": len(t["messages"])}
            return {"thread": thread, "messages": list(t["messages"])}
        raise AssertionError(name)


class _GitHub:
    def __init__(self) -> None:
        self.prs: dict[tuple[str, int], PrState] = {}
        self.reviews: dict[tuple[str, int], list[ReviewInfo]] = {}
        self.review_fails: set[tuple[str, int]] = set()

    def merged(self, repo: str, n: int, *, approved: bool = True) -> str:
        head = _head(repo, n)
        ref = PrRef("SpirrowGames", repo, n)
        self.prs[(repo, n)] = PrState(
            ref=ref,
            resolution=PrResolution.CLOSED,
            closed_at=_CLOSED_AT,
            merged=True,
            head_sha=head,
        )
        state = "APPROVED" if approved else "COMMENTED"
        self.reviews[(repo, n)] = [ReviewInfo("gate", state, head, "2026-12-07T00:00:00Z")]
        return head

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        return self.prs.get(
            (pr.repo, pr.number), PrState(ref=pr, resolution=PrResolution.NOT_FOUND)
        )

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        if (pr.repo, pr.number) in self.review_fails:
            raise GitHubHTTPError("boom")
        return self.reviews.get((pr.repo, pr.number), [])


def _title(repo: str, n: int, owner: str = "SpirrowGames") -> str:
    return f"PR review (develop→main) — {owner}/{repo}#{n}"


def _id_row(project: str, repo: str, n: int) -> LedgerRow:
    return LedgerRow(
        f"T-pr-review-{repo}-{n}",
        project,
        Phase1Class.TERMINAL_MERGED,
        "pr-merged",
        "active",
        f"spirrowgames/{repo}#{n}",
        _CLOSED_AT,
    )


def _classify(
    chat: _Chat, gh: _GitHub, project: str, tid: str, row: LedgerRow | None = None
) -> Any:
    return asyncio.run(classify_entry(chat, gh, project, tid, row))


def _tick(
    chat: _Chat,
    gh: _GitHub,
    only: list[tuple[str, str]],
    *,
    enabled: bool = True,
    rows: list[LedgerRow] | None = None,
    state: State | None = None,
) -> Any:
    settings = Phase2Settings(enabled=enabled, only=frozenset(only))
    return asyncio.run(
        run_only_tick(chat, chat if enabled else None, gh, rows or [], state or {}, _NOW, settings)
    )


# --- reference resolution ---------------------------------------------------------------


def test_title_refs_uses_magickits_two_patterns() -> None:
    assert [r.slug for r in title_refs("x github.com/SpirrowGames/r/pull/5 y")] == [
        "SpirrowGames/r#5"
    ]
    assert [r.slug for r in title_refs(_title(_MW, 669))] == ["SpirrowGames/spirrow-mindwire#669"]
    assert title_refs("no reference here") == []


def test_group_c_shape_filed_in_magickit_with_a_mindwire_pr_passes() -> None:
    chat, gh = _Chat(), _GitHub()
    head = gh.merged("spirrow-mindwire", 228)
    chat.add(_MK, "T-pr-review-spirrow-mindwire-228", _title(_MW, 228), head=head)
    entry = _classify(chat, gh, _MK, "T-pr-review-spirrow-mindwire-228")
    assert entry.cls is EntryClass.PASS
    assert entry.row is not None and entry.row.pr == "SpirrowGames/spirrow-mindwire#228"
    assert entry.row.project == _MK and entry.row.head_sha == head


def test_docs_47_shape_repo_outside_the_config_passes() -> None:
    chat, gh = _Chat(), _GitHub()
    head = gh.merged("spirrow-docs", 47)
    chat.add(_MW, "T-pr-review-spirrow-docs-47", _title("spirrow-docs", 47), head=head)
    assert _classify(chat, gh, _MW, "T-pr-review-spirrow-docs-47").cls is EntryClass.PASS


@pytest.mark.parametrize(
    ("title", "why"),
    [
        ("PR review with no reference", "0 PR references"),
        (_title(_MW, 1) + " and SpirrowGames/spirrow-mindwire#2", "2 PR references"),
        (_title(_MW, 1, owner="Someone"), "not SpirrowGames"),
    ],
)
def test_bad_title_is_unclassifiable(title: str, why: str) -> None:
    chat, gh = _Chat(), _GitHub()
    gh.merged(_MW, 1)
    chat.add(_MW, "T-pr-review-spirrow-mindwire-1", title, head=_head(_MW, 1))
    entry = _classify(chat, gh, _MW, "T-pr-review-spirrow-mindwire-1")
    assert entry.cls is EntryClass.UNCLASSIFIABLE
    assert why in entry.reason


@pytest.mark.parametrize(
    ("tags", "status", "tid", "why"),
    [
        (["naysayer"], "active", "T-pr-review-spirrow-mindwire-1", "tag"),
        (None, "resolved", "T-pr-review-spirrow-mindwire-1", "not 'active'"),
        (None, "active", "T-design-thread-1", "does not start with"),
    ],
)
def test_thread_requirements_are_unclassifiable(
    tags: list[str] | None, status: str, tid: str, why: str
) -> None:
    chat, gh = _Chat(), _GitHub()
    gh.merged(_MW, 1)
    chat.add(_MW, tid, _title(_MW, 1), head=_head(_MW, 1), tags=tags, status=status)
    entry = _classify(chat, gh, _MW, tid)
    assert entry.cls is EntryClass.UNCLASSIFIABLE and why in entry.reason


def test_id_naming_100_and_title_naming_101_is_unclassifiable() -> None:
    chat, gh = _Chat(), _GitHub()
    gh.merged(_MW, 100)
    head = gh.merged(_MW, 101)
    chat.add(_MW, "T-pr-review-spirrow-mindwire-100", _title(_MW, 101), head=head)
    row = _id_row(_MW, _MW, 100)
    for id_row in (row, None):  # Phase 1 parsed the id, or only its tail names the PR
        entry = _classify(chat, gh, _MW, "T-pr-review-spirrow-mindwire-100", id_row)
        assert entry.cls is EntryClass.UNCLASSIFIABLE
        assert "#100" in entry.reason and "#101" in entry.reason


def test_id_and_title_agreeing_passes() -> None:
    chat, gh = _Chat(), _GitHub()
    head = gh.merged(_MW, 100)
    chat.add(_MW, "T-pr-review-spirrow-mindwire-100", _title(_MW, 100), head=head)
    entry = _classify(chat, gh, _MW, "T-pr-review-spirrow-mindwire-100", _id_row(_MW, _MW, 100))
    assert entry.cls is EntryClass.PASS


# --- (G) and (V) classes ----------------------------------------------------------------


def test_proof_gap_closed_unmerged_gate_unverified_and_read_failures() -> None:
    chat, gh = _Chat(), _GitHub()
    gh.merged(_MW, 1, approved=False)
    chat.add(_MW, "T-pr-review-spirrow-mindwire-1", _title(_MW, 1), head=_head(_MW, 1))
    gh.prs[(_MW, 2)] = PrState(
        ref=PrRef("SpirrowGames", _MW, 2),
        resolution=PrResolution.CLOSED,
        closed_at=_CLOSED_AT,
        merged=False,
    )
    chat.add(_MW, "T-pr-review-spirrow-mindwire-2", _title(_MW, 2), head=None)
    gh.merged(_MW, 3)
    chat.add(_MW, "T-pr-review-spirrow-mindwire-3", _title(_MW, 3), head=None)
    gh.merged(_MW, 4)
    gh.review_fails.add((_MW, 4))
    chat.add(_MW, "T-pr-review-spirrow-mindwire-4", _title(_MW, 4), head=_head(_MW, 4))
    gh.prs[(_MW, 5)] = PrState(ref=PrRef("SpirrowGames", _MW, 5), resolution=PrResolution.OPEN)
    chat.add(_MW, "T-pr-review-spirrow-mindwire-5", _title(_MW, 5), head=None)
    got = {
        n: _classify(chat, gh, _MW, f"T-pr-review-spirrow-mindwire-{n}").cls for n in range(1, 6)
    }
    assert got == {
        1: EntryClass.PROOF_GAP,
        2: EntryClass.CLOSED_UNMERGED,
        3: EntryClass.GATE_UNVERIFIED,
        4: EntryClass.UNCLASSIFIABLE,
        5: EntryClass.UNCLASSIFIABLE,
    }


# --- the tick: pre-classification, then close with re-check ------------------------------


def _three(chat: _Chat, gh: _GitHub) -> list[tuple[str, str]]:
    for n in (1, 2, 3):
        chat.add(_MW, f"T-pr-review-spirrow-mindwire-{n}", _title(_MW, n), head=gh.merged(_MW, n))
    return [(_MW, f"T-pr-review-spirrow-mindwire-{n}") for n in (1, 2, 3)]


@pytest.mark.parametrize("broken", ["title", "verdict"])
def test_later_unclassifiable_entry_means_zero_closes(broken: str) -> None:
    chat, gh = _Chat(), _GitHub()
    only = _three(chat, gh)
    later = chat.threads[(_MW, "T-pr-review-spirrow-mindwire-3")]
    if broken == "title":
        later["thread"]["title"] = "no reference"
    else:
        later["messages"].append(
            {
                "msg_id": "x",
                "author": "naysayer-pr-review",
                "role": "naysayer",
                "content": "<!-- mindwire:verdict head_sha= event=COMMENT -->",
            }
        )
    report = _tick(chat, gh, only)
    assert chat.closes == []
    assert report.aborted is not None and report.aborted[1] == "T-pr-review-spirrow-mindwire-3"
    out = report_to_json(report)
    assert out["aborted"]["thread_id"] == "T-pr-review-spirrow-mindwire-3"
    assert [e["class"] for e in out["preclassified"]] == ["pass", "pass", "unclassifiable"]


def test_recheck_unclassifiable_stops_the_tick_after_earlier_closes() -> None:
    chat, gh = _Chat(), _GitHub()
    only = _three(chat, gh)
    # Pre-classification reads #2 once; the re-check just before its close is the 2nd read.
    chat.break_on_read["T-pr-review-spirrow-mindwire-2"] = 2
    report = _tick(chat, gh, only)
    assert chat.closes == ["T-pr-review-spirrow-mindwire-1"]
    assert [a.result for a in report.attempts] == [AttemptResult.CLOSED]
    assert report.aborted is not None and report.aborted[1] == "T-pr-review-spirrow-mindwire-2"
    assert [(r.thread_id, why) for r, why in report.not_reached] == [
        ("T-pr-review-spirrow-mindwire-2", NotReached.ABORTED),
        ("T-pr-review-spirrow-mindwire-3", NotReached.ABORTED),
    ]
    assert report_to_json(report)["closed"][0]["thread_id"] == "T-pr-review-spirrow-mindwire-1"


def test_recheck_fit_fail_is_skipped_and_the_tick_goes_on() -> None:
    chat, gh = _Chat(), _GitHub()
    only = _three(chat, gh)
    # #2 passes pre-classification; the gate's last word changes before its close.
    chat.request_changes_on_read["T-pr-review-spirrow-mindwire-2"] = 2
    report = _tick(chat, gh, only)
    assert [e["class"] for e in report.preclassified] == ["pass"] * 3
    assert chat.closes == ["T-pr-review-spirrow-mindwire-1", "T-pr-review-spirrow-mindwire-3"]
    assert [r.thread_id for r, _ in report.gate_unverified] == ["T-pr-review-spirrow-mindwire-2"]
    assert "gate-unverified at re-check" in report.gate_unverified[0][1]
    assert report.aborted is None


def test_dry_run_prints_the_full_classification_and_sends_nothing() -> None:
    chat, gh = _Chat(), _GitHub()
    only = _three(chat, gh)
    chat.threads[(_MW, "T-pr-review-spirrow-mindwire-2")]["messages"].pop()  # no verdict
    report = _tick(chat, gh, only, enabled=False)
    out = report_to_json(report)
    assert [(e["thread_id"], e["class"]) for e in out["preclassified"]] == [
        ("T-pr-review-spirrow-mindwire-1", "pass"),
        ("T-pr-review-spirrow-mindwire-2", "gate-unverified"),
        ("T-pr-review-spirrow-mindwire-3", "pass"),
    ]
    assert [r["thread_id"] for r in out["would_attempt"]] == [
        "T-pr-review-spirrow-mindwire-1",
        "T-pr-review-spirrow-mindwire-3",
    ]
    assert all(n == "chatroom_get_thread" for n, _ in chat.calls)
    assert chat.closes == []


def test_only_entry_outside_the_list_is_never_touched() -> None:
    chat, gh = _Chat(), _GitHub()
    _three(chat, gh)
    _tick(chat, gh, [(_MW, "T-pr-review-spirrow-mindwire-2")])
    assert chat.closes == ["T-pr-review-spirrow-mindwire-2"]
    touched = {a["thread_id"] for _, a in chat.calls}
    assert touched == {"T-pr-review-spirrow-mindwire-2"}


# --- retry state (gate round 1, objection 1) -----------------------------------------------


def test_only_tick_keeps_retry_state_it_has_no_evidence_about() -> None:
    chat, gh = _Chat(), _GitHub()
    _three(chat, gh)
    backoff = AttemptRecord(_NOW, 4, _CLOSED_AT)
    other = (_MK, "T-pr-review-spirrow-magickit-9")  # outside the allow-list
    unrelated = (_MW, "T-pr-review-spirrow-mindwire-3")  # configured, not allow-listed
    closed = (_MW, "T-pr-review-spirrow-mindwire-2")  # allow-listed, closes this tick
    state: State = {other: backoff, unrelated: backoff, closed: AttemptRecord(_CLOSED_AT, 1)}
    report = _tick(chat, gh, [closed], state=state)
    assert chat.closes == ["T-pr-review-spirrow-mindwire-2"]
    assert report.state == {other: backoff, unrelated: backoff}
    assert closed in state  # the caller's map is not mutated


@pytest.mark.parametrize("only", [[], [(_MW, "T-other")]])
def test_aborted_or_empty_only_tick_keeps_every_record(only: list[tuple[str, str]]) -> None:
    chat, gh = _Chat(), _GitHub()
    _three(chat, gh)
    state: State = {(_MW, "T-pr-review-spirrow-mindwire-1"): AttemptRecord(_NOW, 2, _CLOSED_AT)}
    report = _tick(chat, gh, only, state=state)
    assert chat.closes == []
    assert report.state == state


def test_only_tick_non_pass_entry_keeps_its_record() -> None:
    chat, gh = _Chat(), _GitHub()
    only = _three(chat, gh)
    chat.threads[(_MW, "T-pr-review-spirrow-mindwire-2")]["messages"].pop()  # no verdict
    key = (_MW, "T-pr-review-spirrow-mindwire-2")
    record = AttemptRecord(_CLOSED_AT, 3, _CLOSED_AT)
    report = _tick(chat, gh, only, state={key: record})
    assert report.state == {key: record}
