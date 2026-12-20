"""``--only`` entries for Phase 2: resolve each ledger's PR from its title, then classify it.

T-pr-review-threads-outlive-their-prs msg-11506 as replaced by msg-11508 (naysayer go in the
reply to it). Used only for ``--only`` entries; Phase 1's candidate rows are unchanged.

Reference resolution (msg-11508 §1), for **every** entry:

* the thread id starts with ``T-pr-review-``, the thread carries the ``pr-review`` tag and is
  ``active``;
* the title yields **exactly one** ``owner/repo#n`` or PR URL, with magickit's own
  ``parse_pr_ref`` patterns (``src/magickit/mcp/pr_gate_ledger.py`` at magickit
  ``0b0954493cb7``), because magickit's ``pr_gate_ledger`` close check reads the PR from the
  title (``src/magickit/mcp/tools/chatroom.py:957-960``). The sweep therefore checks the
  same PR magickit will check;
* the owner is ``SpirrowGames`` (compared case-insensitively, as GitHub does);
* when the id also names a PR -- Phase 1 parsed it, or its tail is ``<repo>-<n>`` -- that
  PR must be the title's PR. This is msg-11508's "the ID parses too" rule, checked on the
  id's own tail as well, so a ledger outside the sweep config cannot skip it.

Any failed requirement is ``unclassifiable``. Then (G) on GitHub and (V) on the thread:
pass / proof gap / closed-unmerged / gate-unverified / unclassifiable (msg-11479, msg-11495).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any, Protocol

from spirrow_mindwire.github.client import GitHubHTTPError, PrRef, PrResolution, PrState, ReviewInfo
from spirrow_mindwire.magickit.client import MagickitMcpError

from .phase1 import LEDGER_ID_PREFIX, REASON_PR_MERGED, LedgerRow, Phase1Class
from .phase2 import (
    AttemptRecord,
    AttemptResult,
    GateVerdictUnclassifiableError,
    NotReached,
    Phase2Report,
    Phase2Settings,
    State,
    ToolCaller,
    attempt_close,
    due_at,
    judge_gate_verdict,
    order_candidates,
)

#: The tag every driver-opened ledger carries (magickit ``PR_GATE_THREAD_TAG``).
LEDGER_TAG = "pr-review"
#: The only owner whose PRs an ``--only`` entry may name (msg-11506 §3).
ALLOWED_OWNER = "SpirrowGames"

# magickit's ``_PR_URL_RE`` / ``_PR_SHORT_RE``, copied verbatim (pr_gate_ledger.py:94-95).
_PR_URL_RE = re.compile(r"github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)/pull/(\d+)")
_PR_SHORT_RE = re.compile(r"\b([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+)#(\d+)\b")
#: A ledger id whose tail names a repo and a PR number: ``T-pr-review-<repo>-<n>``.
_ID_TAIL_RE = re.compile(r"^" + re.escape(LEDGER_ID_PREFIX) + r"(.+)-(\d+)$")


class EntryClass(StrEnum):
    PASS = "pass"
    PROOF_GAP = "proof-gap"
    CLOSED_UNMERGED = "closed-unmerged"
    GATE_UNVERIFIED = "gate-unverified"
    UNCLASSIFIABLE = "unclassifiable"
    #: Scheduled ticks only (msg-11660 §1, msg-11703 §1). Never closed, never a stop.
    OPEN = "open"
    NOT_A_LEDGER = "not-a-ledger"
    DESIGN_THREAD = "design-thread"
    #: Scheduled ticks only (msg-12597 S-2, Obj-75-2): an otherwise passing ledger whose PR
    #: repository is no configured project's ``owner/repo``. Never closed, never a stop.
    FOREIGN_REPO = "foreign-repo"


@dataclass(frozen=True)
class EntryResult:
    project: str
    thread_id: str
    cls: EntryClass
    reason: str
    #: The title's ``owner/repo#n`` once resolved; ``None`` before that.
    pr: str | None = None
    #: The row Phase 2 closes. Set only for :attr:`EntryClass.PASS`.
    row: LedgerRow | None = None


class PrReader(Protocol):
    async def fetch_pr_state(self, pr: PrRef) -> PrState: ...

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]: ...


class ThreadReader(Protocol):
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any: ...


def title_refs(title: str) -> list[PrRef]:
    """Every PR reference in ``title``, URL form and short form, in that order."""
    refs = [PrRef(m.group(1), m.group(2), int(m.group(3))) for m in _PR_URL_RE.finditer(title)]
    refs += [PrRef(m.group(1), m.group(2), int(m.group(3))) for m in _PR_SHORT_RE.finditer(title)]
    return refs


def repo_key(owner: str, repo: str) -> tuple[str, str]:
    """A repository's identity: ``owner`` and ``repo`` casefolded.

    The one normalisation for both the title-vs-id check (:func:`_same`) and the scheduled
    tick's repository membership (``scheduled.exclude_foreign``), so the two cannot drift
    apart (PR #715 gate round 1 advisory)."""
    return (owner.casefold(), repo.casefold())


def _same(a: PrRef, b: PrRef) -> bool:
    return repo_key(a.owner, a.repo) == repo_key(b.owner, b.repo) and a.number == b.number


def ref_from_slug(slug: str | None) -> PrRef | None:
    """``owner/repo#n`` as a :class:`PrRef`, or ``None`` when it is not one."""
    if not slug or "#" not in slug or "/" not in slug:
        return None
    owner_repo, number = slug.rsplit("#", 1)
    owner, repo = owner_repo.split("/", 1)
    return PrRef(owner, repo, int(number)) if number.isdigit() else None


def id_mismatch(thread_id: str, id_row: LedgerRow | None, ref: PrRef) -> str | None:
    """Why the id's PR is not the title's PR, or ``None`` when they agree or the id names none."""
    from_row = ref_from_slug(id_row.pr) if id_row is not None else None
    if from_row is not None and not _same(from_row, ref):
        return f"id names {from_row.slug} but the title names {ref.slug}"
    tail = _ID_TAIL_RE.match(thread_id)
    if tail is not None:
        repo, number = tail.group(1), int(tail.group(2))
        if repo.casefold() != ref.repo.casefold() or number != ref.number:
            return f"id names {repo}#{number} but the title names {ref.slug}"
    return None


async def read_ledger_thread(
    mcp: ThreadReader, project: str, thread_id: str
) -> tuple[dict[str, Any], list[Any]] | str:
    """Read one thread in full: ``(thread, messages)``, or the reason it is not readable.

    A read counts as complete only when ``thread.msg_count`` equals the number of messages
    returned (msg-11495 §1).
    """
    try:
        payload = await mcp.call_tool(
            "chatroom_get_thread", {"project": project, "thread_id": thread_id, "mode": "full"}
        )
    except MagickitMcpError as exc:
        return f"thread read failed: {exc}"
    thread = payload.get("thread") if isinstance(payload, dict) else None
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(thread, dict) or not isinstance(messages, list):
        return "thread read returned no thread or message list"
    count = thread.get("msg_count")
    if not isinstance(count, int) or isinstance(count, bool) or count != len(messages):
        return f"thread read incomplete: msg_count={count!r}, got {len(messages)}"
    return thread, messages


async def judge_ledger(
    github: PrReader,
    project: str,
    thread_id: str,
    thread: dict[str, Any],
    messages: list[Any],
    id_row: LedgerRow | None,
    *,
    open_is_known: bool = False,
) -> EntryResult:
    """Classify a ledger thread already read in full. Reads GitHub only; never raises for data.

    ``open_is_known``: a PR GitHub reports as open is :attr:`EntryClass.OPEN` (a known,
    unfinished state the scheduled tick reports and passes over, msg-11660 §1) instead of
    ``unclassifiable`` (what an ``--only`` entry has always made of it).
    """

    def result(cls: EntryClass, reason: str, pr: str | None = None) -> EntryResult:
        return EntryResult(project, thread_id, cls, reason, pr)

    unc = EntryClass.UNCLASSIFIABLE
    if not thread_id.startswith(LEDGER_ID_PREFIX):
        return result(unc, f"thread id does not start with {LEDGER_ID_PREFIX}")
    tags = thread.get("tags")
    if not isinstance(tags, list) or LEDGER_TAG not in tags:
        return result(unc, f"thread does not carry the {LEDGER_TAG!r} tag")
    if thread.get("status") != "active":
        return result(unc, f"thread status is {thread.get('status')!r}, not 'active'")
    title = thread.get("title")
    refs = title_refs(title) if isinstance(title, str) else []
    if len(refs) != 1:
        return result(unc, f"title gives {len(refs)} PR references, not exactly one")
    ref = refs[0]
    if ref.owner.casefold() != ALLOWED_OWNER.casefold():
        return result(unc, f"title names owner {ref.owner!r}, not {ALLOWED_OWNER}")
    mismatch = id_mismatch(thread_id, id_row, ref)
    if mismatch is not None:
        return result(unc, mismatch, ref.slug)

    # (G) on GitHub.
    state = await github.fetch_pr_state(ref)
    if open_is_known and state.resolution is PrResolution.OPEN:
        return result(EntryClass.OPEN, "PR is open", ref.slug)
    if state.resolution is not PrResolution.CLOSED:
        return result(unc, f"PR state is {state.resolution.value}", ref.slug)
    if state.closed_at is None:
        return result(unc, "PR is closed but carries no closed_at", ref.slug)
    if not state.merged:
        return result(EntryClass.CLOSED_UNMERGED, "PR closed without merging", ref.slug)
    head = state.head_sha
    if not head:
        return result(unc, "GitHub reported no head SHA for the merged PR", ref.slug)
    try:
        reviews = await github.fetch_pr_reviews_strict(ref)
    except GitHubHTTPError as exc:
        return result(unc, f"review read failed: {exc}", ref.slug)
    if not any(r.state == "APPROVED" and r.commit_id == head for r in reviews):
        return result(EntryClass.PROOF_GAP, f"no APPROVED review on merged head {head}", ref.slug)

    # (V) on the thread, role=naysayer required.
    try:
        gate = judge_gate_verdict(messages, head)
    except GateVerdictUnclassifiableError as exc:
        return result(unc, str(exc), ref.slug)
    if not gate.passed:
        return result(EntryClass.GATE_UNVERIFIED, gate.reason, ref.slug)
    row = LedgerRow(
        thread_id,
        project,
        Phase1Class.TERMINAL_MERGED,
        REASON_PR_MERGED,
        "active",
        ref.slug,
        state.closed_at,
        None,
        head,
    )
    return EntryResult(project, thread_id, EntryClass.PASS, gate.reason, ref.slug, row)


async def classify_entry(
    mcp: ThreadReader,
    github: PrReader,
    project: str,
    thread_id: str,
    id_row: LedgerRow | None,
) -> EntryResult:
    """Resolve one ``--only`` entry's PR and classify it. Reads only; never raises for data."""
    if not thread_id.startswith(LEDGER_ID_PREFIX):
        return EntryResult(
            project,
            thread_id,
            EntryClass.UNCLASSIFIABLE,
            f"thread id does not start with {LEDGER_ID_PREFIX}",
        )
    loaded = await read_ledger_thread(mcp, project, thread_id)
    if isinstance(loaded, str):
        return EntryResult(project, thread_id, EntryClass.UNCLASSIFIABLE, loaded)
    thread, messages = loaded
    return await judge_ledger(github, project, thread_id, thread, messages, id_row)


def entry_to_json(entry: EntryResult) -> dict[str, Any]:
    return {
        "project": entry.project,
        "thread_id": entry.thread_id,
        "class": entry.cls.value,
        "reason": entry.reason,
        "pr": entry.pr,
    }


async def run_only_tick(
    read_mcp: ThreadReader,
    close_mcp: ToolCaller | None,
    github: PrReader,
    rows: list[LedgerRow],
    state: State,
    now: datetime,
    settings: Phase2Settings,
) -> Phase2Report:
    """One ``--only`` tick (msg-11508 §2-3).

    1. **Pre-classification**, enabled or not: every entry is resolved and classified,
       reads only. If even one is unclassifiable, the tick ends with ``aborted`` set and no
       close is sent (``tests/test_pr_review_sweep_phase2_only.py::
       test_later_unclassifiable_entry_means_zero_closes``).
    2. **Close**, enabled only: the ``pass`` entries, least recently tried first, under the
       usual cap, breaker and backoff. Each is classified again just before its close. A
       fit-fail found only now is skipped; a new unclassifiable stops the tick there, and
       the closes already made stay in the report
       (``tests/test_pr_review_sweep_phase2_only.py::
       test_recheck_unclassifiable_stops_the_tick_after_earlier_closes``; the skip is
       ``tests/test_pr_review_sweep_phase2_only.py::test_recheck_fit_fail_is_skipped_and_the_tick_goes_on``).
    """
    if now.tzinfo is None:
        raise ValueError("run_only_tick needs an aware 'now'")
    if settings.only is None:
        raise ValueError("run_only_tick needs settings.only")
    by_key = {(r.project, r.thread_id): r for r in rows}
    report = Phase2Report(settings=settings, now=now, rows=list(rows))

    entries = [
        await classify_entry(read_mcp, github, project, thread_id, by_key.get((project, thread_id)))
        for project, thread_id in sorted(settings.only)
    ]
    report.preclassified = [entry_to_json(e) for e in entries]
    passed = [e.row for e in entries if e.cls is EntryClass.PASS and e.row is not None]
    # No pruning here, unlike run_tick: an --only tick sees only its own entries, so it has
    # no evidence about any other ledger's eligibility. Every loaded record is kept, and
    # only a record this tick attempts is changed below (popped on close, bumped on
    # refusal). Pinned by tests/test_pr_review_sweep_phase2_only.py::
    # test_only_tick_keeps_retry_state_it_has_no_evidence_about and, through the CLI's
    # state file, tests/test_pr_review_sweep_phase2_cli.py::
    # test_aborted_only_run_keeps_other_ledgers_state_file.
    state = dict(state)
    bad = next((e for e in entries if e.cls is EntryClass.UNCLASSIFIABLE), None)
    if bad is not None:
        report.aborted = (bad.project, bad.thread_id, bad.reason)
        report.not_reached = [(r, NotReached.ABORTED) for r in passed]
        report.state = state
        return report

    await close_passed(read_mcp, close_mcp, github, passed, by_key, state, now, settings, report)
    return report


async def close_passed(
    read_mcp: ThreadReader,
    close_mcp: ToolCaller | None,
    github: PrReader,
    passed: list[LedgerRow],
    by_key: dict[tuple[str, str], LedgerRow],
    state: State,
    now: datetime,
    settings: Phase2Settings,
    report: Phase2Report,
    *,
    recheck_fit_fail_stops: bool = False,
) -> None:
    """Close the pre-classified ``pass`` rows under cap, breaker and backoff; fill ``report``.

    Called only after every entry of the tick was classified and none was unclassifiable.
    Each row is classified again right before its close. A new unclassifiable stops the
    tick there. A row that now fits a non-pass class is skipped, or, with
    ``recheck_fit_fail_stops`` (the scheduled tick, msg-11654 §5), stops the tick too.
    """
    due: list[LedgerRow] = []
    for row in order_candidates(passed, state):
        when = due_at(state.get((row.project, row.thread_id)), settings)
        if when is not None and when > now:
            report.deferred.append((row, when))
        else:
            due.append(row)

    if not settings.enabled:
        report.would_attempt = due[: settings.max_attempts]
        report.not_reached = [(r, NotReached.CAP) for r in due[settings.max_attempts :]]
        report.state = state
        return
    if close_mcp is None:
        raise ValueError("close_passed: enabled but no close client was given")

    streak = 0
    for index, row in enumerate(due):
        if len(report.attempts) >= settings.max_attempts:
            report.not_reached.extend((r, NotReached.CAP) for r in due[index:])
            break
        if streak >= settings.breaker:
            report.not_reached.extend((r, NotReached.BREAKER) for r in due[index:])
            break
        again = await classify_entry(
            read_mcp, github, row.project, row.thread_id, by_key.get((row.project, row.thread_id))
        )
        if again.cls is EntryClass.UNCLASSIFIABLE:
            report.aborted = (row.project, row.thread_id, again.reason)
            report.not_reached.extend((r, NotReached.ABORTED) for r in due[index:])
            break
        if again.cls is not EntryClass.PASS or again.row is None:
            why = f"{again.cls.value} at re-check: {again.reason}"
            report.gate_unverified.append((row, why))
            if recheck_fit_fail_stops:
                report.aborted = (row.project, row.thread_id, why)
                report.not_reached.extend((r, NotReached.ABORTED) for r in due[index + 1 :])
                break
            continue
        outcome = await attempt_close(close_mcp, again.row, settings)
        report.attempts.append(outcome)
        key = (row.project, row.thread_id)
        if outcome.result is AttemptResult.CLOSED:
            state.pop(key, None)
            streak = 0
            continue
        streak += 1
        previous = state.get(key)
        refusals = (previous.consecutive_refusals if previous else 0) + 1
        first = previous.first_refused_at if previous and previous.first_refused_at else now
        state[key] = AttemptRecord(now, refusals, first)

    report.breaker_tripped = streak >= settings.breaker
    report.state = state


__all__ = [
    "ALLOWED_OWNER",
    "LEDGER_TAG",
    "EntryClass",
    "EntryResult",
    "PrReader",
    "ThreadReader",
    "classify_entry",
    "close_passed",
    "entry_to_json",
    "id_mismatch",
    "judge_ledger",
    "read_ledger_thread",
    "ref_from_slug",
    "repo_key",
    "run_only_tick",
    "title_refs",
]
