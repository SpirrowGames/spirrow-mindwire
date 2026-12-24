"""CLI wiring for Phase 1, and the machine check behind "it writes nothing"."""

from __future__ import annotations

import asyncio
import importlib.util
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from spirrow_mindwire.github.client import PrRef, PrResolution, PrState
from spirrow_mindwire.pr_review_sweep.config import ProjectEntry
from spirrow_mindwire.pr_review_sweep.phase1 import Phase1Class

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "pr_review_sweep_phase1.py"
_CLOSED_AT = datetime(2026, 9, 1, 12, 0, tzinfo=UTC)
_ENTRY = ProjectEntry(project="spirrow-mindwire", owner="SpirrowGames", repo="spirrow-mindwire")


def _load() -> ModuleType:
    spec = importlib.util.spec_from_file_location("pr_review_sweep_phase1_cli", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_MODULE = _load()


class _Mcp:
    def __init__(self, threads: list[dict[str, Any]], events: list[str]) -> None:
        self._threads = threads
        self._events = events
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if int(arguments.get("offset") or 0) > 0:
            return {"items": [], "total": 0}
        if name == "chatroom_list_threads":
            return {"items": self._threads, "total": len(self._threads)}
        if name == "chatroom_list_events":
            cutoff = datetime.fromisoformat(arguments["since"])
            items = [{"timestamp": t} for t in self._events if datetime.fromisoformat(t) >= cutoff]
            return {"items": items, "total": len(items)}
        raise AssertionError(f"unexpected tool {name}")


class _GitHub:
    def __init__(self, states: dict[int, PrState]) -> None:
        self._states = states
        self.asked: list[int] = []

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        self.asked.append(pr.number)
        return self._states[pr.number]


def _closed(number: int, *, merged: bool) -> PrState:
    return PrState(
        ref=PrRef("SpirrowGames", "spirrow-mindwire", number),
        resolution=PrResolution.CLOSED,
        closed_at=_CLOSED_AT,
        merged=merged,
    )


def test_sweep_project_classifies_and_filters() -> None:
    threads = [
        {"thread_id": "T-pr-review-spirrow-mindwire-1", "status": "active"},
        {"thread_id": "T-pr-review-spirrow-mindwire-2", "status": "parked"},
        {"thread_id": "T-pr-review-spirrow-mindwire-3", "status": "resolved"},
        {"thread_id": "T-pr-review-173", "status": "active"},
        {"thread_id": "T-pr-review-threads-outlive-their-prs", "status": "active"},
        {"thread_id": "T-something-else", "status": "active"},
    ]
    events = [
        (_CLOSED_AT - timedelta(minutes=5)).isoformat(),
        (_CLOSED_AT + timedelta(minutes=5)).isoformat(),
    ]
    mcp = _Mcp(threads, events)
    github = _GitHub({1: _closed(1, merged=True), 2: _closed(2, merged=False)})

    rows, excluded = asyncio.run(_MODULE.sweep_project(_MODULE.ReadOnlyMcp(mcp), github, _ENTRY))

    by_id = {r.thread_id: r for r in rows}
    assert by_id["T-pr-review-spirrow-mindwire-1"].cls is Phase1Class.TERMINAL_MERGED
    assert by_id["T-pr-review-spirrow-mindwire-1"].post_terminal_messages == 1
    # parked is in scope and NOT protected: S1 is not a gate in Phase 1.
    assert by_id["T-pr-review-spirrow-mindwire-2"].cls is Phase1Class.TERMINAL_CLOSED
    assert by_id["T-pr-review-173"].cls is Phase1Class.UNPARSEABLE
    assert by_id["T-pr-review-threads-outlive-their-prs"].cls is Phase1Class.UNPARSEABLE
    assert "T-something-else" not in by_id
    assert [e.thread_id for e in excluded] == ["T-pr-review-spirrow-mindwire-3"]
    # The resolved thread and the unparseable ids cost no GitHub call.
    assert sorted(github.asked) == [1, 2]


def test_open_pr_issues_no_event_query() -> None:
    mcp = _Mcp([{"thread_id": "T-pr-review-spirrow-mindwire-9", "status": "active"}], [])
    ref = PrRef("SpirrowGames", "spirrow-mindwire", 9)
    github = _GitHub({9: PrState(ref=ref, resolution=PrResolution.OPEN)})
    rows, _ = asyncio.run(_MODULE.sweep_project(_MODULE.ReadOnlyMcp(mcp), github, _ENTRY))
    assert rows[0].cls is Phase1Class.OPEN
    assert [name for name, _ in mcp.calls] == ["chatroom_list_threads"]


def test_allowlist_is_two_reads() -> None:
    assert {"chatroom_list_threads", "chatroom_list_events"} == _MODULE.READ_ONLY_TOOLS


@pytest.mark.parametrize(
    "tool", ["chatroom_post_message", "chatroom_close_thread", "chatroom_get_thread"]
)
def test_any_other_tool_raises(tool: str) -> None:
    mcp = _Mcp([], [])
    with pytest.raises(_MODULE.Phase1WriteAttemptedError):
        asyncio.run(_MODULE.ReadOnlyMcp(mcp).call_tool(tool, {}))
    assert mcp.calls == []


def test_phase1_classifies_receiving_threads_against_their_pr() -> None:
    """Phase 1 still classifies a receiving thread against its PR.

    §C-10 ("closes with its PR") is withdrawn (T-gate-request-receiving-thread-leftovers
    v1.2 item 3): Phase 2 reports such a row as ``not-a-ledger`` and never closes it — see
    ``::test_phase2_skips_a_receiving_thread_and_closes_the_ledger_after_it``.
    """
    threads = [
        {"thread_id": "T-gate-request-spirrow-mindwire-4", "status": "active"},
        {"thread_id": "T-gate-request-spirrow-mindwire-5", "status": "active"},
        {"thread_id": "T-gate-request-other-6", "status": "active"},
    ]
    ref = PrRef("SpirrowGames", "spirrow-mindwire", 5)
    github = _GitHub(
        {4: _closed(4, merged=False), 5: PrState(ref=ref, resolution=PrResolution.OPEN)}
    )
    rows, _ = asyncio.run(
        _MODULE.sweep_project(_MODULE.ReadOnlyMcp(_Mcp(threads, [])), github, _ENTRY)
    )
    by_id = {r.thread_id: r for r in rows}
    assert by_id["T-gate-request-spirrow-mindwire-4"].cls is Phase1Class.TERMINAL_CLOSED
    assert by_id["T-gate-request-spirrow-mindwire-4"].is_close_candidate
    assert by_id["T-gate-request-spirrow-mindwire-5"].cls is Phase1Class.OPEN
    assert by_id["T-gate-request-other-6"].cls is Phase1Class.UNPARSEABLE
    assert sorted(github.asked) == [4, 5]
    # Phase 0's measurement still reads ledgers only.
    assert _ENTRY.pr_number_for_thread("T-gate-request-spirrow-mindwire-4") is None


def test_receiving_thread_parser_keys_on_repo_not_project() -> None:
    """PR #614 gate Obj-1: repo ``acme/Widgets`` mapped to project ``product``.

    The producer names the thread after the (lower-cased) repository, so the sweep's parser
    must too, or the receiving thread is unparseable and never closes with its PR.
    """
    from spirrow_mindwire.pr_event_advance.auto_gate.request import receiving_thread_id

    entry = ProjectEntry(project="product", owner="acme", repo="Widgets")
    produced = receiving_thread_id(PrRef("acme", "Widgets", 7))
    assert produced == "T-gate-request-widgets-7"
    assert entry.pr_number_for_receiving_thread(produced) == 7
    assert entry.pr_number_for_receiving_thread("T-gate-request-product-7") is None

    threads = [{"thread_id": produced, "status": "active"}]
    closed = PrState(
        ref=PrRef("acme", "Widgets", 7),
        resolution=PrResolution.CLOSED,
        closed_at=_CLOSED_AT,
        merged=True,
    )
    github = _GitHub({7: closed})
    rows, _ = asyncio.run(
        _MODULE.sweep_project(_MODULE.ReadOnlyMcp(_Mcp(threads, [])), github, entry)
    )
    assert [r.thread_id for r in rows] == [produced]
    assert rows[0].cls is Phase1Class.TERMINAL_MERGED
    assert rows[0].is_close_candidate
    assert github.asked == [7]


class _Phase2Chat:
    """Phase 2's chatroom: a receiving thread holding a post-2026-12-11 relay, and a ledger."""

    def __init__(self, relay_tid: str, ledger_tid: str, head: str) -> None:
        self.relay_tid, self.ledger_tid, self.head = relay_tid, ledger_tid, head
        self.status: dict[str, str] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        tid = arguments["thread_id"]
        if name == "chatroom_close_thread":
            self.status[tid] = "resolved"
            return {"ok": True}
        if name == "chatroom_get_thread" and arguments.get("mode") == "full":
            if tid == self.relay_tid:
                # The relay carries both markers; check (V) raises on it (msg-13339).
                content = (
                    f"<!-- mindwire:verdict head_sha={self.head} event=APPROVE -->\n"
                    f"<!-- mindwire:verdict-base base_sha={'e' * 40} -->"
                )
                author, role = "pr-gate-relay", None
            else:
                content = f"<!-- mindwire:verdict head_sha={self.head} event=APPROVE -->"
                author, role = "naysayer-pr-review", "naysayer"
            messages = [
                {"msg_id": "msg-0", "author": "orchestrator", "content": "open"},
                {"msg_id": "msg-1", "author": author, "role": role, "content": content},
            ]
            return {
                "thread": {"status": self.status.get(tid, "active"), "msg_count": 2},
                "messages": messages,
            }
        if name == "chatroom_get_thread":
            return {"thread": {"status": self.status.get(tid, "active")}}
        raise AssertionError(name)


def test_phase2_skips_a_receiving_thread_and_closes_the_ledger_after_it() -> None:
    """T-gate-request-receiving-thread-leftovers v1.2 item 3 (a), Phase 1 -> Phase 2.

    A merged PR's receiving thread is reported ``not-a-ledger``: no check (V) read, no close.
    It sorts before the ledger (``order_candidates``), so before the fix check (V) raised on
    its relay and the tick stopped; now the ledger behind it is closed.
    """
    from spirrow_mindwire.pr_review_sweep.phase2 import (
        Phase2Settings,
        order_candidates,
        report_to_json,
        run_tick,
    )

    head = "a" * 40
    relay_tid = "T-gate-request-spirrow-mindwire-4"
    ledger_tid = "T-pr-review-spirrow-mindwire-9"
    threads = [
        {"thread_id": ledger_tid, "status": "active"},
        {"thread_id": relay_tid, "status": "active"},
    ]

    def merged(n: int) -> PrState:
        return PrState(
            ref=PrRef("SpirrowGames", "spirrow-mindwire", n),
            resolution=PrResolution.CLOSED,
            closed_at=_CLOSED_AT,
            merged=True,
            head_sha=head,
        )

    rows, _ = asyncio.run(
        _MODULE.sweep_project(
            _MODULE.ReadOnlyMcp(_Mcp(threads, [])), _GitHub({4: merged(4), 9: merged(9)}), _ENTRY
        )
    )
    by_id = {r.thread_id: r for r in rows}
    assert by_id[relay_tid].cls is Phase1Class.TERMINAL_MERGED
    assert by_id[ledger_tid].cls is Phase1Class.TERMINAL_MERGED
    # The real processing order puts the receiving thread first.
    assert [r.thread_id for r in order_candidates(rows, {})] == [relay_tid, ledger_tid]

    chat = _Phase2Chat(relay_tid, ledger_tid, head)
    now = _CLOSED_AT + timedelta(days=1)
    report = asyncio.run(run_tick(chat, rows, {}, now, Phase2Settings(enabled=True)))

    assert report.aborted is None
    assert [r.thread_id for r in report.not_a_ledger] == [relay_tid]
    assert all(a.get("thread_id") != relay_tid for _, a in chat.calls)
    assert [a["thread_id"] for n, a in chat.calls if n == "chatroom_close_thread"] == [ledger_tid]
    assert [a.row.thread_id for a in report.closed] == [ledger_tid]
    assert chat.status[ledger_tid] == "resolved"
    assert report_to_json(report)["not_a_ledger"] == [
        {"project": "spirrow-mindwire", "thread_id": relay_tid, "pr": by_id[relay_tid].pr}
    ]
