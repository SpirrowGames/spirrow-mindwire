"""``mindwire pr-ownership`` — which loop threads are carrying a PR right now (read only).

T-out-of-loop-develop-prs-have-no-merger (design: Bohr msg-12298 / msg-12300 / msg-12302,
naysayer go Einstein round 5). A PR made outside the loop (a direct session, a bot) can pass the
gate and then sit with nobody's turn on it, while the PR page shows it as "waiting for the
loop's merge". magickit owns the PR page and already reads GitHub (reviews, ``statusCheckRollup``,
``mergeable``, the current head). What only mindwire can read is the *route*: which unresolved
loop thread, if any, currently has this PR on its turn. This module returns exactly that and
nothing else — no CI, no conflict, no gate verdict, no current head. magickit compares the
evidence against the current head and decides what the page shows.

The contract (msg-12302 §2)
---------------------------

For each PR ref this returns:

* ``unread`` — ``True`` when any thread that had to be read could not be (the listing of a
  project, or one thread). Evidence read from the other threads is still returned.
* ``evidence`` — one row per thread, ``{project, thread, route, evidence_head}``, never collapsed
  to one route, so a stale row in one thread cannot hide a live one in another. The consumer's
  head filter (msg-12302 §3, magickit's side) applies to ``confirmed`` and ``handed_to_human``
  rows only: such a row whose ``evidence_head`` is not the current head — a different sha, or
  ``None`` because the relay heading carried no sha — is set aside as unconfirmed evidence
  *before* the routes are ranked. ``reviewing`` rows always carry ``None`` and are **not**
  head-filtered: they are kept and ranked as they are. A ``None`` on a relay row means "head
  unknown", not "stale head"; msg-12302 shows both as "no confirmed route for the current head".

Only the **latest message** of each **unresolved** thread is read — the message the conductor
reads to decide whose turn it is (ADR-2026-10-09-23 is the conductor model; its body was not read
for this module). Receiving threads (``T-gate-request-*``) and ``T-pr-review-*`` threads are
skipped. A latest message is evidence for PR ``P`` when, and only when:

=================  ====================================================  ====================
route              latest message                                        evidence_head
=================  ====================================================  ====================
confirmed          a ``pr-gate-relay`` post whose heading names ``P`` and  the heading's sha
                   whose handoff resolves to a roster persona             (``None`` if absent)
reviewing          any post whose handoff is ``NEXT: pr-review P``        ``None``
handed_to_human    a ``pr-gate-relay`` post whose heading names ``P`` and  the heading's sha
                   whose handoff resolves to the human                    (``None`` if absent)
=================  ====================================================  ====================

Everything else is not evidence: ``BLOCKED-ON: pr`` (it waits for a merge, it does not do one),
``STOP: done``, a relay for ``P`` that is no longer the latest message, a persona hand-off whose
latest message names another PR. These rules are pinned by ``tests/test_pr_ownership.py``
(``test_old_relay_with_latest_naming_another_pr_is_not_evidence``,
``test_blocked_on_pr_is_not_evidence``, ``test_stop_done_unresolved_is_not_evidence``,
``test_receiving_and_pr_review_threads_are_skipped``).

Handoffs are resolved by :func:`~spirrow_mindwire.conductor.handoff.resolve_handoff` with the same
inputs the conductor passes for a thread's latest message (body, roster, ``next_participant``,
``posted_at``), so "whose turn" cannot mean one thing here and another in the conductor.

This module never writes: the CLI wraps its MCP client in
:class:`~spirrow_mindwire.magickit.read_only.ReadOnlyMcp` with :data:`READ_TOOLS`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Protocol

from .chatroom.status import FINISHED_STATUSES
from .conductor.gate_records import (
    RELAY_AUTHOR,
    is_receiving_thread,
    relay_heading_head,
    relay_heading_pr_ref,
)
from .conductor.handoff import HandoffKind, posted_at_of, resolve_handoff
from .github.client import parse_pr_ref
from .magickit.client import MagickitMcpError
from .value_objects import Role

#: Chatroom tools this module may call. The CLI enforces it with ``ReadOnlyMcp``.
READ_TOOLS: Final[frozenset[str]] = frozenset({"chatroom_list_threads", "chatroom_get_thread"})
#: The per-PR review threads; skipped like the receiving threads (msg-12302 §2).
PR_REVIEW_THREAD_PREFIX: Final = "T-pr-review-"
_THREAD_PAGE: Final = 200


class OwnershipRoute(StrEnum):
    """What one thread's latest message says about a PR (msg-12302 §2)."""

    CONFIRMED = "confirmed"
    REVIEWING = "reviewing"
    HANDED_TO_HUMAN = "handed_to_human"


@dataclass(frozen=True)
class Evidence:
    """One thread's evidence for one PR."""

    project: str
    thread: str
    route: OwnershipRoute
    evidence_head: str | None

    def as_dict(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "thread": self.thread,
            "route": self.route.value,
            "evidence_head": self.evidence_head,
        }


@dataclass
class PrOwnership:
    """The answer for one PR ref: every evidence row, plus whether a read failed."""

    pr: str
    unread: bool = False
    evidence: list[Evidence] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "pr": self.pr,
            "unread": self.unread,
            "evidence": [e.as_dict() for e in self.evidence],
        }


def canonical_pr(text: str) -> str | None:
    """The ``owner/repo#n`` slug of ``text``, case-folded for comparison, or ``None``."""
    ref = parse_pr_ref(text)
    return ref.slug.casefold() if ref is not None else None


def is_skipped_thread(thread_id: str) -> bool:
    """Receiving threads and ``T-pr-review-*`` threads carry no route (msg-12302 §2)."""
    return is_receiving_thread(thread_id) or thread_id.startswith(PR_REVIEW_THREAD_PREFIX)


def tail_evidence(
    latest: Mapping[str, Any], roster: Mapping[str, Role]
) -> tuple[str, OwnershipRoute, str | None] | None:
    """``(pr slug, route, evidence_head)`` for a thread's latest message, or ``None``.

    The slug is case-folded (:func:`canonical_pr`). Pure; the thread-level filters (resolved,
    skipped prefixes) are the caller's. See the module docstring for the table.
    """
    body = str(latest.get("content", ""))
    raw_field = latest.get("next_participant")
    handoff = resolve_handoff(
        body,
        roster,
        next_participant=raw_field if isinstance(raw_field, str) and raw_field.strip() else None,
        posted_at=posted_at_of(dict(latest)),
    )
    if handoff.kind is HandoffKind.PR_REVIEW:
        slug = canonical_pr(handoff.token or "")
        return (slug, OwnershipRoute.REVIEWING, None) if slug is not None else None
    if str(latest.get("author", "")) != RELAY_AUTHOR:
        return None
    heading_ref = relay_heading_pr_ref(body)
    slug = canonical_pr(heading_ref) if heading_ref is not None else None
    if slug is None:
        return None
    if handoff.kind is HandoffKind.ROLE:
        return slug, OwnershipRoute.CONFIRMED, relay_heading_head(body)
    if handoff.kind is HandoffKind.HUMAN:
        return slug, OwnershipRoute.HANDED_TO_HUMAN, relay_heading_head(body)
    return None


@dataclass(frozen=True)
class ThreadRead:
    """One unresolved, non-skipped thread as read: its latest message, or a read failure."""

    project: str
    thread: str
    latest: Mapping[str, Any] | None
    failed: bool = False


def collect(
    prs: Sequence[str], reads: Iterable[ThreadRead], roster: Mapping[str, Role]
) -> list[PrOwnership]:
    """Fold thread reads into one :class:`PrOwnership` per requested PR (pure).

    A failed read sets ``unread`` on **every** requested PR: an unreadable thread may be the one
    carrying any of them (``tests/test_pr_ownership.py::test_one_unreadable_thread_sets_unread_
    and_keeps_the_rest``). ``prs`` that do not parse as a PR ref raise ``ValueError``.
    """
    answers: dict[str, PrOwnership] = {}
    for pr in prs:
        ref = parse_pr_ref(pr)
        if ref is None:
            raise ValueError(f"not a PR ref: {pr!r}")
        answers.setdefault(ref.slug.casefold(), PrOwnership(pr=ref.slug))
    for read in reads:
        if read.failed:
            for each in answers.values():
                each.unread = True
            continue
        if read.latest is None:
            continue
        found = tail_evidence(read.latest, roster)
        if found is None:
            continue
        slug, route, head = found
        target = answers.get(slug)
        if target is not None:
            target.evidence.append(Evidence(read.project, read.thread, route, head))
    return list(answers.values())


# --- I/O ----------------------------------------------------------------------------------------


class ToolCaller(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


async def read_threads(mcp: ToolCaller, projects: Iterable[str]) -> list[ThreadRead]:
    """Every unresolved, non-skipped thread of ``projects`` with its latest message.

    A :class:`MagickitMcpError` from the listing yields one failed read for the project, and one
    from a thread read (or a payload :func:`thread_read_from_payload` cannot interpret) a failed
    read for that thread, so ``unread`` is set
    (``tests/test_pr_ownership.py::test_listing_failure_sets_unread``,
    ``::test_malformed_thread_sets_unread_without_stale_evidence_and_keeps_healthy``,
    ``::test_unreadable_thread_in_pass_sets_unread_and_keeps_the_rest``). Other exceptions are
    not caught here. A thread that reads back as finished (closed between the listing and the
    read) is dropped (``::test_thread_resolved_at_read_time_is_dropped``).
    """
    from .pr_event_advance.runner import list_open_threads

    reads: list[ThreadRead] = []
    for project in projects:
        try:
            thread_ids = await list_open_threads(mcp, project, page_size=_THREAD_PAGE)
        except MagickitMcpError:
            reads.append(ThreadRead(project, "*", None, failed=True))
            continue
        for thread_id in thread_ids:
            if is_skipped_thread(thread_id):
                continue
            reads.append(await _read_one(mcp, project, thread_id))
    return reads


async def _read_one(mcp: ToolCaller, project: str, thread_id: str) -> ThreadRead:
    try:
        payload = await mcp.call_tool(
            "chatroom_get_thread", {"project": project, "thread_id": thread_id, "mode": "full"}
        )
    except MagickitMcpError:
        return ThreadRead(project, thread_id, None, failed=True)
    return thread_read_from_payload(project, thread_id, payload)


def thread_read_from_payload(project: str, thread_id: str, payload: Any) -> ThreadRead:
    """Turn one ``chatroom_get_thread`` payload into a :class:`ThreadRead` (pure).

    "Could not establish" is kept apart from "established there is nothing": any payload this
    cannot interpret is a **failed** read, never a clean absence and never an older message
    promoted to the tail (``tests/test_pr_ownership.py::test_malformed_payload_is_a_failed_read``).
    Failed: a non-dict envelope; ``thread`` not a dict; ``thread.status`` not a non-empty string;
    ``messages`` not a list; a last element that is not a dict or whose ``content`` is not a
    string. A finished status is a clean drop; an empty ``messages`` list is a clean "no
    latest message" (``::test_empty_message_list_is_a_clean_absence``).
    """
    failed = ThreadRead(project, thread_id, None, failed=True)
    if not isinstance(payload, dict):
        return failed
    thread = payload.get("thread")
    messages = payload.get("messages")
    if not isinstance(thread, dict) or not isinstance(messages, list):
        return failed
    status = thread.get("status")
    if not isinstance(status, str) or not status.strip():
        return failed
    if status in FINISHED_STATUSES:
        return ThreadRead(project, thread_id, None)
    if not messages:
        return ThreadRead(project, thread_id, None)
    latest = messages[-1]
    if not isinstance(latest, dict) or not isinstance(latest.get("content"), str):
        return failed
    return ThreadRead(project, thread_id, latest)


async def ownership(
    mcp: ToolCaller, prs: Sequence[str], projects: Iterable[str], roster: Mapping[str, Role]
) -> list[PrOwnership]:
    """Read ``projects`` and answer for ``prs`` (the CLI's whole pass)."""
    return collect(prs, await read_threads(mcp, projects), roster)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--pr", action="append", required=True, help="owner/repo#n or a PR URL (repeatable)"
    )
    parser.add_argument("--projects", required=True, help="comma-separated chatroom projects")
    parser.add_argument("--url", default=None, help="magickit MCP URL (default: in-code/env)")


def run(args: argparse.Namespace) -> int:
    """Print ``{"prs": [...]}`` as ASCII JSON. Exit 0 the pass ran, 2 bad input, 1 it crashed.

    A thread that could not be read is not a crash: it is ``unread: true`` in the answer.
    """
    from .config import load_settings
    from .magickit.client import StreamableHttpChatroomMcp
    from .magickit.read_only import ReadOnlyMcp

    projects = sorted({p.strip() for p in args.projects.split(",") if p.strip()})
    bad = [pr for pr in args.pr if canonical_pr(pr) is None]
    if bad or not projects:
        print(f"pr-ownership: bad --pr {bad!r} or empty --projects", file=sys.stderr)
        return 2
    try:
        mcp = ReadOnlyMcp(StreamableHttpChatroomMcp(args.url), READ_TOOLS, label="pr-ownership")
        roster = dict(load_settings().conductor.roster)
        answers = asyncio.run(ownership(mcp, args.pr, projects, roster))
    except Exception as exc:
        print(f"pr-ownership: pass failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps({"prs": [a.as_dict() for a in answers]}, ensure_ascii=True, sort_keys=True))
    return 0
