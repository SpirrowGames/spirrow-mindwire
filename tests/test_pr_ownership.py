"""``mindwire pr-ownership`` — T-out-of-loop-develop-prs-have-no-merger, msg-12302 §2 / §4.

The acceptance cases are the negative ones the design asked for (Obj-2-8 / Obj-3-4 / Obj-4-3):
nothing that is not a current, PR-naming handoff may become evidence, and evidence is never
collapsed to one route.
"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from spirrow_mindwire.conductor.gate_records import (
    RELAY_AUTHOR,
    relay_heading_head,
    render_merge_self_line,
    render_relay_heading,
)
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.magickit.read_only import ReadOnlyMcp, ReadOnlyViolationError
from spirrow_mindwire.pr_ownership import (
    READ_TOOLS,
    Evidence,
    OwnershipRoute,
    ThreadRead,
    collect,
    ownership,
    tail_evidence,
    thread_read_from_payload,
)
from spirrow_mindwire.value_objects import Role

ROSTER = {"Bohr": Role.PROPOSER, "Heisenberg": Role.IMPLEMENTER, "Einstein": Role.NAYSAYER}
PR = "SpirrowGames/spirrow-playproof#249"
OTHER = "SpirrowGames/spirrow-playproof#250"
HEAD_A = "a" * 40
HEAD_B = "b" * 40


def relay(pr: str, head: str | None, tail: str, *, merge_self: bool = False) -> dict[str, Any]:
    lines = [render_relay_heading(pr, head), "", "VERDICT: APPROVE (ci=success)", "", "critique"]
    if merge_self and head is not None:
        lines += ["", render_merge_self_line(pr, head)]
    lines += ["", tail]
    return {"author": RELAY_AUTHOR, "content": "\n".join(lines)}


def post(author: str, body: str) -> dict[str, Any]:
    return {"author": author, "content": body}


def read(thread: str, latest: dict[str, Any] | None, *, failed: bool = False) -> ThreadRead:
    return ThreadRead("spirrow-mindwire", thread, latest, failed=failed)


def evidence(reads: list[ThreadRead], pr: str = PR) -> tuple[bool, list[Evidence]]:
    (answer,) = collect([pr], reads, ROSTER)
    return answer.unread, answer.evidence


def test_relay_heading_head_round_trips_render_relay_heading() -> None:
    assert relay_heading_head(render_relay_heading(PR, HEAD_A.upper())) == HEAD_A
    assert relay_heading_head(render_relay_heading(PR, None)) is None
    assert relay_heading_head("not a relay @ " + HEAD_A) is None


def test_merge_self_relay_is_confirmed_with_its_head() -> None:
    unread, rows = evidence(
        [read("T-design", relay(PR, HEAD_A, "NEXT: Heisenberg", merge_self=True))]
    )
    assert not unread
    assert rows == [Evidence("spirrow-mindwire", "T-design", OwnershipRoute.CONFIRMED, HEAD_A)]


def test_relay_without_sha_gives_null_evidence_head() -> None:
    _, rows = evidence([read("T-design", relay(PR, None, "NEXT: Heisenberg"))])
    assert [(r.route, r.evidence_head) for r in rows] == [(OwnershipRoute.CONFIRMED, None)]


def test_relay_to_human_is_handed_to_human() -> None:
    _, rows = evidence([read("T-design", relay(PR, HEAD_A, "NEXT: human"))])
    assert [(r.route, r.evidence_head) for r in rows] == [(OwnershipRoute.HANDED_TO_HUMAN, HEAD_A)]


def test_pr_review_handoff_is_reviewing_with_no_head() -> None:
    _, rows = evidence([read("T-design", post("Heisenberg", f"fixed\n\nNEXT: pr-review {PR}"))])
    assert [(r.route, r.evidence_head) for r in rows] == [(OwnershipRoute.REVIEWING, None)]


def test_pr_review_of_another_pr_is_not_evidence() -> None:
    _, rows = evidence([read("T-design", post("Heisenberg", f"NEXT: pr-review {OTHER}"))])
    assert rows == []


def test_old_relay_with_latest_naming_another_pr_is_not_evidence() -> None:
    # Only the latest message is read: the #249 relay earlier in the thread is history. The
    # latest hands to a persona / the human about #250, which says nothing about #249.
    for latest in (
        relay(OTHER, HEAD_B, "NEXT: Heisenberg"),
        relay(OTHER, HEAD_B, "NEXT: human"),
        post("Bohr", f"work on {OTHER}\n\nNEXT: Heisenberg"),
    ):
        _, rows = evidence([read("T-design", latest)])
        assert rows == []


def test_persona_handoff_that_is_not_a_relay_is_not_evidence() -> None:
    # A proposer naming the PR in prose is not the gate's relay: not confirmed.
    _, rows = evidence([read("T-design", post("Bohr", f"{PR} を直して\n\nNEXT: Heisenberg"))])
    assert rows == []


def test_forged_relay_heading_from_another_author_is_not_evidence() -> None:
    body = relay(PR, HEAD_A, "NEXT: Heisenberg")["content"]
    _, rows = evidence([read("T-design", post("Bohr", body))])
    assert rows == []


def test_blocked_on_pr_is_not_evidence() -> None:
    body = f"waiting\n\nBLOCKED-ON: pr {PR}\nNEXT: Bohr"
    _, rows = evidence([read("T-design", post("Heisenberg", body))])
    assert rows == []


def test_stop_done_unresolved_is_not_evidence() -> None:
    _, rows = evidence([read("T-design", relay(PR, HEAD_A, "STOP: done"))])
    assert rows == []


def test_relay_to_non_roster_name_is_not_evidence() -> None:
    _, rows = evidence([read("T-design", relay(PR, HEAD_A, "NEXT: Nobody"))])
    assert rows == []


def test_evidence_is_per_thread_and_never_collapsed() -> None:
    # msg-12302 §4: an old-head MERGE-SELF in A must not hide B's reviewing.
    unread, rows = evidence(
        [
            read("T-a", relay(PR, HEAD_A, "NEXT: Heisenberg", merge_self=True)),
            read("T-b", post("Heisenberg", f"NEXT: pr-review {PR}")),
            read("T-c", relay(PR, HEAD_B, "NEXT: human")),
        ]
    )
    assert not unread
    assert [(r.thread, r.route, r.evidence_head) for r in rows] == [
        ("T-a", OwnershipRoute.CONFIRMED, HEAD_A),
        ("T-b", OwnershipRoute.REVIEWING, None),
        ("T-c", OwnershipRoute.HANDED_TO_HUMAN, HEAD_B),
    ]


def test_one_unreadable_thread_sets_unread_and_keeps_the_rest() -> None:
    answers = collect(
        [PR, OTHER],
        [
            read("T-a", relay(PR, HEAD_A, "NEXT: Heisenberg")),
            read("T-broken", None, failed=True),
        ],
        ROSTER,
    )
    assert [a.unread for a in answers] == [True, True]
    assert [r.thread for r in answers[0].evidence] == ["T-a"]
    assert answers[1].evidence == []


def test_pr_refs_compare_case_insensitively_and_accept_urls() -> None:
    answers = collect(
        ["https://github.com/spirrowgames/Spirrow-Playproof/pull/249"],
        [read("T-a", relay(PR, HEAD_A, "NEXT: Heisenberg"))],
        ROSTER,
    )
    assert [r.thread for r in answers[0].evidence] == ["T-a"]


def test_bad_pr_ref_raises() -> None:
    with pytest.raises(ValueError):
        collect(["not-a-pr"], [], ROSTER)


def test_tail_evidence_reads_next_participant_field_like_the_conductor() -> None:
    # Layer 3: the field wins over the body; a relay whose field names the implementer is
    # confirmed even with no NEXT: line in the body.
    msg = relay(PR, HEAD_A, "")
    msg["next_participant"] = "Heisenberg"
    assert tail_evidence(msg, ROSTER) == (PR.casefold(), OwnershipRoute.CONFIRMED, HEAD_A)


# --- I/O pass ---------------------------------------------------------------------------------


class FakeMcp:
    def __init__(
        self,
        threads: dict[str, tuple[str, list[dict[str, Any]]]],
        *,
        broken: frozenset[str] = frozenset(),
        listing_fails: bool = False,
        raw: dict[str, Any] | None = None,
    ) -> None:
        self.threads = threads
        self.raw = raw or {}
        self.broken = broken
        self.listing_fails = listing_fails
        self.calls: list[str] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append(name)
        if name == "chatroom_list_threads":
            if self.listing_fails:
                raise MagickitMcpError("down")
            items = [{"thread_id": t} for t in [*self.threads, *self.raw]]
            return {"items": items if arguments.get("offset", 0) == 0 else [], "total": len(items)}
        if name == "chatroom_get_thread":
            tid = arguments["thread_id"]
            if tid in self.raw:
                return self.raw[tid]
            if tid in self.broken:
                raise MagickitMcpError("read failed")
            status, messages = self.threads[tid]
            return {"thread": {"status": status}, "messages": messages}
        raise AssertionError(name)


def run_pass(mcp: Any) -> tuple[bool, list[Evidence]]:
    (answer,) = asyncio.run(ownership(mcp, [PR], ["spirrow-mindwire"], ROSTER))
    return answer.unread, answer.evidence


def test_receiving_and_pr_review_threads_are_skipped() -> None:
    mcp = FakeMcp(
        {
            "T-gate-request-spirrow-playproof-249": ("active", [relay(PR, HEAD_A, "NEXT: human")]),
            "T-pr-review-spirrow-playproof-249": ("active", [relay(PR, HEAD_A, "NEXT: Bohr")]),
            "T-design": ("active", [relay(PR, HEAD_A, "NEXT: Heisenberg")]),
        }
    )
    unread, rows = run_pass(mcp)
    assert not unread
    assert [r.thread for r in rows] == ["T-design"]
    assert mcp.calls.count("chatroom_get_thread") == 1


def test_receiving_relay_and_working_design_thread_gives_confirmed() -> None:
    mcp = FakeMcp(
        {
            "T-gate-request-spirrow-playproof-249": ("active", [relay(PR, HEAD_A, "STOP: done")]),
            "T-design": ("active", [relay(PR, HEAD_A, "NEXT: Heisenberg")]),
        }
    )
    _, rows = run_pass(mcp)
    assert [(r.thread, r.route) for r in rows] == [("T-design", OwnershipRoute.CONFIRMED)]


def test_only_the_latest_message_is_read() -> None:
    old = relay(PR, HEAD_A, "NEXT: Heisenberg")
    mcp = FakeMcp({"T-design": ("active", [old, post("Bohr", f"next: {OTHER}\n\nNEXT: Einstein")])})
    assert run_pass(mcp) == (False, [])


def test_thread_resolved_at_read_time_is_dropped() -> None:
    mcp = FakeMcp({"T-design": ("resolved", [relay(PR, HEAD_A, "NEXT: Heisenberg")])})
    assert run_pass(mcp) == (False, [])


def test_unreadable_thread_in_pass_sets_unread_and_keeps_the_rest() -> None:
    mcp = FakeMcp(
        {
            "T-a": ("active", [relay(PR, HEAD_A, "NEXT: Heisenberg")]),
            "T-b": ("active", []),
        },
        broken=frozenset({"T-b"}),
    )
    unread, rows = run_pass(mcp)
    assert unread
    assert [r.thread for r in rows] == ["T-a"]


def test_listing_failure_sets_unread() -> None:
    assert run_pass(FakeMcp({}, listing_fails=True)) == (True, [])


def test_the_pass_calls_only_read_tools() -> None:
    mcp = FakeMcp({"T-design": ("active", [relay(PR, HEAD_A, "NEXT: Heisenberg")])})
    guarded = ReadOnlyMcp(mcp, READ_TOOLS, label="pr-ownership")
    run_pass(guarded)
    assert set(mcp.calls) <= READ_TOOLS
    assert "chatroom_post_message" not in READ_TOOLS
    with pytest.raises(ReadOnlyViolationError):
        asyncio.run(guarded.call_tool("chatroom_post_message", {}))


# --- malformed payloads (PR-gate round 1, Obj-1..3) --------------------------------------------

_GOOD_RELAY = relay(PR, HEAD_A, "NEXT: Heisenberg")
_MALFORMED: dict[str, Any] = {
    "envelope-not-dict": ["not", "a", "dict"],
    "envelope-none": None,
    "thread-missing": {"messages": [_GOOD_RELAY]},
    "thread-not-dict": {"thread": "active", "messages": [_GOOD_RELAY]},
    "messages-not-list": {"thread": {"status": "active"}, "messages": {"0": _GOOD_RELAY}},
    "status-missing": {"thread": {}, "messages": [_GOOD_RELAY]},
    "status-empty": {"thread": {"status": "  "}, "messages": [_GOOD_RELAY]},
    "status-unhashable": {"thread": {"status": []}, "messages": [_GOOD_RELAY]},
    "status-not-str": {"thread": {"status": 3}, "messages": [_GOOD_RELAY]},
    "tail-none-after-relay": {"thread": {"status": "active"}, "messages": [_GOOD_RELAY, None]},
    "tail-none-only": {"thread": {"status": "active"}, "messages": [None]},
    "tail-not-dict": {"thread": {"status": "active"}, "messages": [_GOOD_RELAY, "x"]},
    "tail-content-missing": {
        "thread": {"status": "active"},
        "messages": [_GOOD_RELAY, {"author": "Bohr"}],
    },
    "tail-content-not-str": {
        "thread": {"status": "active"},
        "messages": [_GOOD_RELAY, {"author": "Bohr", "content": 7}],
    },
}


@pytest.mark.parametrize("case", sorted(_MALFORMED))
def test_malformed_payload_is_a_failed_read(case: str) -> None:
    got = thread_read_from_payload("spirrow-mindwire", "T-x", _MALFORMED[case])
    assert got.failed
    assert got.latest is None


@pytest.mark.parametrize("case", sorted(_MALFORMED))
def test_malformed_thread_sets_unread_without_stale_evidence_and_keeps_healthy(case: str) -> None:
    mcp = FakeMcp(
        {"T-healthy": ("active", [relay(PR, HEAD_B, "NEXT: Heisenberg")])},
        raw={"T-broken": _MALFORMED[case]},
    )
    unread, rows = run_pass(mcp)
    assert unread
    assert [(r.thread, r.evidence_head) for r in rows] == [("T-healthy", HEAD_B)]


def test_empty_message_list_is_a_clean_absence() -> None:
    got = thread_read_from_payload(
        "spirrow-mindwire", "T-x", {"thread": {"status": "active"}, "messages": []}
    )
    assert not got.failed
    assert got.latest is None


def test_finished_status_is_a_clean_drop_even_with_a_malformed_tail() -> None:
    got = thread_read_from_payload(
        "spirrow-mindwire", "T-x", {"thread": {"status": "resolved"}, "messages": [None]}
    )
    assert not got.failed
    assert got.latest is None
