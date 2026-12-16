"""The scheduled PR-review sweep: close passing ledgers under the standing approval.

T-pr-review-threads-outlive-their-prs. The approval is the human's msg-11643 with its
reading fixed in msg-11684 (ruling A); the design is msg-11654, revised by msg-11660 §1-§2
and msg-11703 §1, and passed by the naysayer in the reply to msg-11703.

What one tick does
==================

1. **List every configured project completely** (:func:`list_threads_strict`). A page
   that is not a well-formed page, or a listing that ends before ``total``, is a stop:
   "all entries" cannot be established, so nothing closes in any project.
2. **Classify every listed thread before the first close** (:func:`classify_listed`):

   * a finished status (``resolved`` and the like) is out of scope and not counted;
   * an id that does not start with ``T-pr-review-`` is skipped silently, except a
     ``T-gate-request-*`` receiving thread, which Phase 1 used to list as a close
     candidate: it is reported as ``not-a-ledger`` (msg-11703 §1 item 2);
   * a ``T-pr-review-*`` thread is read in full. A failed or incomplete read is
     ``unclassifiable``. A thread read in full without the ``pr-review`` tag is
     ``not-a-ledger``;
   * a tagged thread listed in the config's ``design_threads`` is ``design-thread`` only
     when its title names **no** PR; a listed thread whose title names a PR is
     ``unclassifiable`` (msg-11703 §1 item 3);
   * every other tagged thread is judged like an ``--only`` entry
     (:func:`~spirrow_mindwire.pr_review_sweep.allowlist.judge_ledger`): the PR comes
     from the title and must agree with the id (msg-11703 §1 item 1), then (G) and (V).
     A PR GitHub reports as open is ``open``;
   * a ledger that would otherwise be ``pass`` but whose PR repository is no configured
     project's ``owner/repo`` is ``foreign-repo`` (msg-12597 S-2, :func:`exclude_foreign`).
     Only a pass is checked, so every earlier rule (including the stop on a title that
     names more or fewer than one PR) is unchanged.

3. **If even one thread is unclassifiable, nothing closes** (msg-11684 condition 2).
4. Otherwise the ``pass`` ledgers are closed under the cap, the breaker and the backoff,
   each classified again right before its close. Every other class is never closed and
   is listed by id and class in the report (msg-11684 condition 1).

A re-check that finds a non-pass class also stops the tick (msg-11654 §5). What stops a
tick is :func:`stop_reasons`; the caller sets the latch from it.

Closing happens only when the CLI's ``run --enable`` asks for it and the latch is clear
(``scheduled_cli.run_once``).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from spirrow_mindwire.chatroom.status import is_terminal_status
from spirrow_mindwire.magickit.client import MagickitMcpError

from .allowlist import (
    LEDGER_TAG,
    EntryClass,
    EntryResult,
    PrReader,
    ThreadReader,
    close_passed,
    entry_to_json,
    judge_ledger,
    read_ledger_thread,
    ref_from_slug,
    title_refs,
)
from .phase0 import INTAKE_STATUSES
from .phase1 import LEDGER_ID_PREFIX, LedgerRow
from .phase2 import NotReached, Phase2Report, Phase2Settings, State, ToolCaller

#: The review-request receiving thread prefix (``conductor.gate_records``). Kept literal
#: here so this module does not import the conductor; pinned equal by
#: ``::test_receiving_prefix_matches_the_conductor``.
RECEIVING_THREAD_PREFIX = "T-gate-request-"

#: Page size of the strict listing.
LIST_PAGE = 200

#: Every chatroom tool the scheduled tick reads with. Both are reads.
SCHEDULED_READ_TOOLS = frozenset({"chatroom_list_threads", "chatroom_get_thread"})


class IncompleteListingError(Exception):
    """A project's thread listing could not be read completely."""


async def list_threads_strict(mcp: ThreadReader, project: str) -> list[dict[str, Any]]:
    """Every thread in ``project``, paged; raises :class:`IncompleteListingError` otherwise.

    Unlike Phase 0's lenient lister, every page must be a dict with an ``items`` list and
    an integer ``total``, and the pages must add up to ``total`` exactly. The first page's
    ``total`` is pinned: a later page reporting another total, or repeating a thread id
    already listed, means a thread may have moved between pages and been missed, so the
    listing is incomplete (gate round 3 @ 9ceec257 objection 1, ruled in msg-12171).
    Pinned by
    ``test_strict_listing_rejects_a_changed_total`` and
    ``test_strict_listing_rejects_a_repeated_thread_id``.
    """
    out: list[dict[str, Any]] = []
    seen: set[str] = set()
    first_total: int | None = None
    offset = 0
    while True:
        try:
            page = await mcp.call_tool(
                "chatroom_list_threads",
                {"project": project, "limit": LIST_PAGE, "offset": offset},
            )
        except MagickitMcpError as exc:
            raise IncompleteListingError(f"{project}: listing failed: {exc}") from exc
        if not isinstance(page, dict):
            raise IncompleteListingError(f"{project}: listing page is not an object")
        items = page.get("items")
        total = page.get("total")
        if not isinstance(items, list) or not isinstance(total, int) or isinstance(total, bool):
            raise IncompleteListingError(f"{project}: listing page has no items list or total")
        if not all(isinstance(i, dict) for i in items):
            raise IncompleteListingError(f"{project}: listing page holds a non-object item")
        if first_total is None:
            first_total = total
        elif total != first_total:
            raise IncompleteListingError(
                f"{project}: listing total changed from {first_total} to {total} between pages"
            )
        for item in items:
            tid = item.get("thread_id")
            if isinstance(tid, str) and tid:
                if tid in seen:
                    raise IncompleteListingError(f"{project}: listing returned thread {tid} twice")
                seen.add(tid)
        out.extend(items)
        offset += len(items)
        if offset >= total:
            if offset != total:
                raise IncompleteListingError(
                    f"{project}: listing returned {offset} threads, total says {total}"
                )
            return out
        if not items:
            raise IncompleteListingError(
                f"{project}: listing stopped at {offset} of {total} threads"
            )


async def classify_listed(
    mcp: ThreadReader,
    github: PrReader,
    project: str,
    listed: dict[str, Any],
    design_threads: frozenset[tuple[str, str]],
) -> EntryResult | None:
    """Classify one listed thread. ``None`` means out of the sweep's scope altogether."""
    thread_id = listed.get("thread_id")
    if not isinstance(thread_id, str) or not thread_id:
        return EntryResult(project, "", EntryClass.UNCLASSIFIABLE, "listed thread has no id")
    is_ledger_id = thread_id.startswith(LEDGER_ID_PREFIX)
    if not is_ledger_id and not thread_id.startswith(RECEIVING_THREAD_PREFIX):
        return None
    status = listed.get("status")
    if isinstance(status, str) and is_terminal_status(status):
        return None
    if not isinstance(status, str) or status not in INTAKE_STATUSES:
        return EntryResult(
            project, thread_id, EntryClass.UNCLASSIFIABLE, f"unrecognised status {status!r}"
        )
    if not is_ledger_id:
        return EntryResult(
            project,
            thread_id,
            EntryClass.NOT_A_LEDGER,
            f"id does not start with {LEDGER_ID_PREFIX}",
        )

    loaded = await read_ledger_thread(mcp, project, thread_id)
    if isinstance(loaded, str):
        return EntryResult(project, thread_id, EntryClass.UNCLASSIFIABLE, loaded)
    thread, messages = loaded
    tags = thread.get("tags")
    if not isinstance(tags, list):
        return EntryResult(project, thread_id, EntryClass.UNCLASSIFIABLE, "thread has no tag list")
    if LEDGER_TAG not in tags:
        return EntryResult(project, thread_id, EntryClass.NOT_A_LEDGER, f"no {LEDGER_TAG!r} tag")
    if (project, thread_id) in design_threads:
        title = thread.get("title")
        if not isinstance(title, str):
            return EntryResult(
                project, thread_id, EntryClass.UNCLASSIFIABLE, "listed design thread has no title"
            )
        refs = title_refs(title)
        if refs:
            return EntryResult(
                project,
                thread_id,
                EntryClass.UNCLASSIFIABLE,
                f"listed design thread's title names {refs[0].slug}",
            )
        return EntryResult(project, thread_id, EntryClass.DESIGN_THREAD, "listed in design_threads")
    return await judge_ledger(
        github, project, thread_id, thread, messages, None, open_is_known=True
    )


def repo_key(owner: str, repo: str) -> tuple[str, str]:
    """A repository's identity for :func:`exclude_foreign`: ``owner`` and ``repo`` casefolded,
    the normalisation the title-vs-id check uses (``allowlist._same``)."""
    return (owner.casefold(), repo.casefold())


def exclude_foreign(entry: EntryResult, repos: frozenset[tuple[str, str]]) -> EntryResult:
    """``entry`` unchanged, or ``foreign-repo`` for a pass whose PR repo is not in ``repos``.

    msg-12597 S-2 (Obj-75-2, the cut): only a ``pass`` is looked at, so a ledger that is
    unclassifiable, a design thread or any other class keeps its class and its stop. The
    PR is compared as the full ``owner/repo`` against every configured project's, so a
    ledger filed under one configured project for another configured project's repo still
    passes. A pass whose PR cannot be read back is unclassifiable (fail-closed).
    Pinned in ``tests/test_pr_review_sweep_scheduled.py`` by
    ``::test_foreign_repo_ledger_is_never_attempted``,
    ``::test_configured_repo_filed_under_another_configured_project_still_passes``,
    ``::test_ambiguous_title_with_a_foreign_reference_still_stops`` and
    ``::test_exclude_foreign_leaves_every_other_class_alone``.
    """
    if entry.cls is not EntryClass.PASS:
        return entry
    ref = ref_from_slug(entry.pr)
    if ref is None:
        return EntryResult(
            entry.project,
            entry.thread_id,
            EntryClass.UNCLASSIFIABLE,
            f"passing ledger has no readable PR ({entry.pr!r})",
            entry.pr,
        )
    if repo_key(ref.owner, ref.repo) in repos:
        return entry
    return EntryResult(
        entry.project,
        entry.thread_id,
        EntryClass.FOREIGN_REPO,
        f"{ref.owner}/{ref.repo} is not the repository of any configured project",
        entry.pr,
    )


@dataclass(frozen=True)
class ScheduledInputs:
    """What one scheduled tick needs besides its clients.

    ``repos`` is every configured project's :func:`repo_key`. It has no default: a tick
    built without it would read every pass as ``foreign-repo``, so leaving it out is a
    ``TypeError``, not a silent change of what may close.
    """

    projects: tuple[str, ...]
    design_threads: frozenset[tuple[str, str]] = frozenset()
    repos: frozenset[tuple[str, str]] = field(kw_only=True)


async def run_scheduled_tick(
    read_mcp: ThreadReader,
    close_mcp: ToolCaller | None,
    github: PrReader,
    inputs: ScheduledInputs,
    state: State,
    now: datetime,
    settings: Phase2Settings,
    report: Phase2Report | None = None,
) -> Phase2Report:
    """One scheduled tick. See the module docstring for the order of steps.

    ``report``, when given, is filled in place and returned. The caller that passes it
    keeps every attempt made so far even when the tick raises part-way, so a close that
    went through is still in the run record
    (``::test_exception_after_a_close_keeps_the_close_in_the_record``).

    Zero closes on: an incomplete listing of any project
    (``::test_incomplete_listing_of_one_project_means_zero_closes``)
    and one unclassifiable thread among passes
    (``::test_one_unclassifiable_thread_means_zero_closes``).
    """
    if now.tzinfo is None:
        raise ValueError("run_scheduled_tick needs an aware 'now'")
    if settings.only is not None:
        raise ValueError("run_scheduled_tick: an --only tick goes through run_only_tick")
    if report is None:
        report = Phase2Report(settings=settings, now=now, rows=[])
    elif report.settings is not settings:
        raise ValueError("run_scheduled_tick: the report was built with other settings")
    state = dict(state)
    report.state = state

    listed: list[tuple[str, dict[str, Any]]] = []
    for project in inputs.projects:
        try:
            threads = await list_threads_strict(read_mcp, project)
        except IncompleteListingError as exc:
            report.aborted = (project, "", str(exc))
            report.preclassified = []
            return report
        listed.extend((project, t) for t in threads)

    entries: list[EntryResult] = []
    for project, t in listed:
        entry = await classify_listed(read_mcp, github, project, t, inputs.design_threads)
        if entry is not None:
            entries.append(exclude_foreign(entry, inputs.repos))
    report.preclassified = [entry_to_json(e) for e in entries]
    passed = [e.row for e in entries if e.cls is EntryClass.PASS and e.row is not None]
    report.rows = list(passed)

    bad = next((e for e in entries if e.cls is EntryClass.UNCLASSIFIABLE), None)
    if bad is not None:
        report.aborted = (bad.project, bad.thread_id, bad.reason)
        report.not_reached = [(r, NotReached.ABORTED) for r in passed]
        return report

    # Every entry classified, so this tick sees every ledger of every configured project:
    # a retry record whose ledger is no longer a pass is stale, drop it (rule 2', as
    # run_tick's prune does). Only after the unclassifiable abort above: a ledger whose
    # read failed is indeterminate and keeps its retry record (gate round 3 #4; pinned by
    # tests/test_pr_review_sweep_scheduled.py
    # ``::test_unclassifiable_ledger_keeps_its_retry_record``).
    keep = {(r.project, r.thread_id) for r in passed}
    for key in [k for k in state if k[0] in inputs.projects and k not in keep]:
        state.pop(key)

    by_key: dict[tuple[str, str], LedgerRow] = {}
    await close_passed(
        read_mcp,
        close_mcp,
        github,
        passed,
        by_key,
        state,
        now,
        settings,
        report,
        recheck_fit_fail_stops=True,
    )
    return report


def stop_reasons(report: Phase2Report) -> list[str]:
    """Why this tick counts as stopped (msg-11654 §5). Empty means it ran clean.

    A stop sets the latch; while it is set every later scheduled tick runs as a dry run.
    """
    reasons: list[str] = []
    if report.aborted is not None:
        project, thread_id, why = report.aborted
        reasons.append(f"aborted at {project}/{thread_id or '-'}: {why}")
    if report.breaker_tripped:
        reasons.append("breaker tripped")
    for (project, thread_id), rec in report.needs_human:
        reasons.append(
            f"needs_human: {project}/{thread_id} refused {rec.consecutive_refusals} times"
        )
    return reasons


__all__ = [
    "LIST_PAGE",
    "RECEIVING_THREAD_PREFIX",
    "SCHEDULED_READ_TOOLS",
    "IncompleteListingError",
    "ScheduledInputs",
    "classify_listed",
    "exclude_foreign",
    "list_threads_strict",
    "repo_key",
    "run_scheduled_tick",
    "stop_reasons",
]
