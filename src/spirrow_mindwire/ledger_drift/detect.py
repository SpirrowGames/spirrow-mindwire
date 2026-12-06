"""Pure detection: merged PRs + threads + tasks in, drift sections out. No I/O.

Design v0.3 (msg-9524 / msg-9526). The sections and what bounds each of them:

* ``not_started`` — (a) a task linked to a PR merged into develop inside the window, whose
  ledger status is still ``not_started``.
* ``pr_record`` — (a') a task linked to such a PR whose notes never mention the PR number.
  This is a *record check* candidate only; it says nothing about whether the task is complete
  (msg-9526 Obj-2-3).
* ``unlinked_prs`` — a PR in the window whose thread / task could not be resolved, with why.
* ``close_candidates`` — (c) an open thread with one or more linked tasks, every one of them
  ``completed``. Over every open thread, not bounded by the window (Obj-2-1). A completed task
  does not prove the thread's job is done, so this is a candidate list, never a close.
* ``stale_blocked_by`` — (d) a ``blocked_by`` entry that points at a ``completed`` task. Over the
  whole ledger, not bounded by the window (Obj-2-1). Detection only: removing it is magickit's.
* ``planned_writes`` — what Slice 2 would have written for (a) / (a'), as data only
  (T-ledger-writeback-after-conditional-update v0.3 / v0.3.1, human ruling B): ledger_drift stays
  read-only, these are rows in the report. See :func:`planned_writes`.
* ``released`` — (b) per PR in the window, whether the repo's latest formal release contains its
  merge commit. Report only; the verdicts are computed by the read layer.

Linking: PR -> thread uses :func:`resolve_thread_link` (the PR body's ``Thread:`` /
``Closes-thread:`` lines, de-duplicated per ``(project, id)``), so one PR yields at most one
thread. Thread -> task uses ``related_tasks`` when non-empty, else the tags matching
``^T\\d+$`` exactly, resolved inside the thread's own project. The thread id is never parsed
for a task number (``T-t232-phase-b`` was about T243).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..pr_event_advance.auto_gate.decide import resolve_thread_link

TASK_TAG_RE = re.compile(r"^T\d+$")
COMPLETED = "completed"
NOT_STARTED = "not_started"


class Section(StrEnum):
    NOT_STARTED = "not_started"
    PR_RECORD = "pr_record"
    UNLINKED_PRS = "unlinked_prs"
    CLOSE_CANDIDATES = "close_candidates"
    STALE_BLOCKED_BY = "stale_blocked_by"
    PLANNED_WRITES = "planned_writes"
    RELEASED = "released"


#: The sections bounded by the PR window (msg-9526 Obj-2-1); the others read everything.
WINDOWED_SECTIONS = frozenset(
    {
        Section.NOT_STARTED,
        Section.PR_RECORD,
        Section.UNLINKED_PRS,
        Section.PLANNED_WRITES,
        Section.RELEASED,
    }
)

_PR_SECTION_NEEDS = frozenset({"prs", "linked_threads", "tasks", "linked_tasks"})

#: Which inputs each section needs to have been read completely. ``tasks`` is the report
#: project's own ledger; ``linked_tasks`` is another project's ledger, loaded only because a PR
#: links a thread there. ``unlinked_prs`` needs both: its ``task-not-in-ledger`` reason reads the
#: task map, so a failed task listing must not pass that conclusion off as complete (PR #585 gate
#: objection 2).
NEEDS: Mapping[Section, frozenset[str]] = {
    Section.NOT_STARTED: _PR_SECTION_NEEDS,
    Section.PR_RECORD: _PR_SECTION_NEEDS,
    Section.UNLINKED_PRS: _PR_SECTION_NEEDS,
    Section.CLOSE_CANDIDATES: frozenset({"open_threads", "tasks"}),
    Section.STALE_BLOCKED_BY: frozenset({"tasks"}),
    # Derived from (a) / (a'), so it needs exactly what they need.
    Section.PLANNED_WRITES: _PR_SECTION_NEEDS,
    # One row per PR in the window; a failed release / compare read is an ``undetermined`` row.
    Section.RELEASED: frozenset({"prs"}),
}


class PlannedOp(StrEnum):
    """The two operations Slice 2 would have sent (never sent: human ruling B)."""

    UPDATE_STATUS = "update_status"
    APPEND_NOTE = "append_note"


class ReleaseVerdict(StrEnum):
    """(b): is the PR's merge commit in the repo's latest formal release (v0.2 Obj-1-3)?"""

    INCLUDED = "included"
    NOT_INCLUDED = "not-included"
    #: The release listing was read and is empty. Never a failed read (that is undetermined).
    NO_RELEASE = "no-release"
    #: Could not be told (auth, rate limit, transport, an unexpected status); carries a reason.
    UNDETERMINED = "undetermined"


IN_PROGRESS = "in_progress"


class UnlinkedReason(StrEnum):
    # The three resolve_thread_link outcomes (msg-9524 Obj-1-1), spelled as it spells them.
    NO_THREAD = "no-thread"
    AMBIGUOUS = "ambiguous"
    THREAD_LINE_UNPARSED = "thread-line-unparsed"
    #: The project of an unqualified ``Thread:`` id could not be told (repo maps to none/many).
    PROJECT_UNKNOWN = "project-unknown"
    #: The linked thread could not be found in the chatroom.
    THREAD_NOT_FOUND = "thread-not-found"
    #: The linked thread names no task (empty ``related_tasks`` and no ``T<n>`` tag).
    THREAD_HAS_NO_TASK = "thread-has-no-task"
    #: The linked thread names a task id the ledger does not hold.
    TASK_NOT_IN_LEDGER = "task-not-in-ledger"


@dataclass(frozen=True)
class MergedPr:
    repo: str  # owner/repo
    number: int
    merged_at: str
    base: str
    body: str
    #: The project the PR's repo belongs to (``None`` when not provably unique).
    project: str | None
    #: GitHub's ``merge_commit_sha`` ((b) compares it with the latest release tag).
    merge_commit_sha: str = ""

    @property
    def ref(self) -> str:
        return f"{self.repo}#{self.number}"


@dataclass(frozen=True)
class ThreadInfo:
    project: str
    thread_id: str
    status: str
    owner: str = ""
    #: ``human`` / ``agent`` / ``unknown`` (settled_close's owner check, by the I/O layer).
    owner_kind: str = "unknown"
    #: settled_close already closes it (agent owner, proposer ``STOP: done`` head).
    settled_close_target: bool = False
    related_tasks: tuple[str, ...] = ()
    tags: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, project: str, thread: Mapping[str, Any]) -> ThreadInfo:
        return cls(
            project=project,
            thread_id=str(thread.get("thread_id") or thread.get("id") or ""),
            status=str(thread.get("status") or ""),
            owner=str(thread.get("owner") or ""),
            related_tasks=_str_tuple(thread.get("related_tasks")),
            tags=_str_tuple(thread.get("tags")),
        )


@dataclass(frozen=True)
class TaskInfo:
    project: str
    task_id: str
    status: str
    notes: str = ""
    blocked_by: tuple[str, ...] = ()

    @classmethod
    def from_payload(cls, project: str, task: Mapping[str, Any]) -> TaskInfo:
        notes = task.get("notes")
        if not isinstance(notes, str):
            # Magickit keeps notes in the description (ledger_notes.py appends there).
            notes = task.get("description")
        return cls(
            project=project,
            task_id=str(task.get("task_id") or task.get("id") or ""),
            status=str(task.get("status") or ""),
            notes=notes if isinstance(notes, str) else "",
            blocked_by=_str_tuple(task.get("blocked_by")),
        )


def _str_tuple(value: object) -> tuple[str, ...]:
    if isinstance(value, str):
        return (value,) if value.strip() else ()
    if isinstance(value, list | tuple):
        return tuple(str(v) for v in value if isinstance(v, str | int) and str(v).strip())
    return ()


def thread_task_ids(thread: ThreadInfo) -> tuple[str, ...]:
    """``related_tasks`` when non-empty, else the ``^T\\d+$`` tags. Never the thread id."""
    if thread.related_tasks:
        return tuple(dict.fromkeys(thread.related_tasks))
    return tuple(dict.fromkeys(t for t in thread.tags if TASK_TAG_RE.match(t)))


def pr_mentioned(notes: str, number: int) -> bool:
    """Does ``notes`` mention PR ``number`` as ``#<n>`` (not as a prefix of a longer number)?"""
    return re.search(rf"#{number}(?!\d)", notes) is not None


@dataclass(frozen=True)
class PrLink:
    """Where one PR lands: a thread key, or why it does not."""

    pr: MergedPr
    thread_key: tuple[str, str] | None = None
    reason: UnlinkedReason | None = None
    detail: tuple[str, ...] = ()


def link_pr(pr: MergedPr) -> PrLink:
    """PR -> ``(project, thread_id)`` through :func:`resolve_thread_link`, or the reason why not."""
    link = resolve_thread_link(pr.body, pr.project)
    if link.noop is not None or link.thread_id is None:
        reason = UnlinkedReason(link.noop.value) if link.noop else UnlinkedReason.NO_THREAD
        return PrLink(pr=pr, reason=reason, detail=link.ids)
    project = link.thread_project or pr.project
    if project is None:
        return PrLink(pr=pr, reason=UnlinkedReason.PROJECT_UNKNOWN, detail=link.ids)
    return PrLink(pr=pr, thread_key=(project, link.thread_id))


@dataclass
class SectionResult:
    complete: bool = True
    reasons: list[str] = field(default_factory=list)
    rows: list[dict[str, Any]] = field(default_factory=list)
    #: Named side lists that are not rows and not counted (``planned_writes``'s
    #: ``foreign_project``). Dropped with the rows when the section is incomplete.
    extra: dict[str, list[dict[str, Any]]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"complete": self.complete}
        if self.complete:
            out["count"] = len(self.rows)
            out["rows"] = self.rows
            out.update(self.extra)
        else:
            # An incomplete section carries no count (msg-9526 Obj-2-2): a partial number read
            # as a whole one is the silent loss T42 forbids.
            out["incomplete_reasons"] = self.reasons
        return out


def detect(
    *,
    prs: Iterable[PrLink],
    threads: Mapping[tuple[str, str], ThreadInfo | None],
    open_threads: Iterable[ThreadInfo],
    tasks: Mapping[tuple[str, str], TaskInfo],
    incomplete: Mapping[str, str] | None = None,
    project: str | None = None,
    releases: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[Section, SectionResult]:
    """Every section. ``incomplete`` maps an input name (see :data:`NEEDS`) to why it is partial.

    ``threads`` holds every PR-linked thread that was looked up (``None``: looked up, not found).
    ``tasks`` is keyed ``(project, task_id)`` and may hold another project's tasks, loaded to
    resolve a cross-project PR link. ``project`` is the report's own project: (c) and (d) read
    only its threads and tasks, so a foreign ledger loaded for PR resolution never changes them
    (PR #585 gate objection 3). ``None`` keeps every project (the pure-core tests' shape).
    ``releases`` maps a PR ref (``owner/repo#n``) to its (b) row from the read layer; a PR with
    no entry is reported ``undetermined`` (``not checked``), never dropped.
    """
    out = {s: SectionResult() for s in Section}

    # PR-window sections: (a), (a'), unlinked.
    by_task: dict[tuple[str, str], dict[str, MergedPr]] = {}
    multi: set[tuple[str, str]] = set()
    pr_links = list(prs)
    for link in pr_links:
        if link.thread_key is None:
            out[Section.UNLINKED_PRS].rows.append(_unlinked(link.pr, link.reason, link.detail))
            continue
        thread = threads.get(link.thread_key)
        label = ("/".join(link.thread_key),)
        if thread is None:
            out[Section.UNLINKED_PRS].rows.append(
                _unlinked(link.pr, UnlinkedReason.THREAD_NOT_FOUND, label)
            )
            continue
        ids = thread_task_ids(thread)
        if not ids:
            out[Section.UNLINKED_PRS].rows.append(
                _unlinked(link.pr, UnlinkedReason.THREAD_HAS_NO_TASK, label)
            )
            continue
        for task_id in ids:
            key = (thread.project, task_id)
            by_task.setdefault(key, {})[link.pr.ref] = link.pr
            if len(ids) > 1:
                multi.add(key)

    for key in sorted(by_task):
        prs_here = [by_task[key][ref] for ref in sorted(by_task[key])]
        task = tasks.get(key)
        if task is None:
            for pr in prs_here:
                out[Section.UNLINKED_PRS].rows.append(
                    _unlinked(pr, UnlinkedReason.TASK_NOT_IN_LEDGER, ("/".join(key),))
                )
            continue
        base = {
            "project": key[0],
            "task_id": key[1],
            "status": task.status,
            # The thread linked several tasks: listed in full, flagged (msg-9524 紐づけ).
            "multiple_candidates": key in multi,
        }
        if task.status == NOT_STARTED:
            out[Section.NOT_STARTED].rows.append(base | {"prs": [p.ref for p in prs_here]})
        missing = [p for p in prs_here if not pr_mentioned(task.notes, p.number)]
        if missing:
            out[Section.PR_RECORD].rows.append(
                base | {"prs_not_in_notes": [p.ref for p in missing]}
            )
        planned = planned_writes(task, missing)
        if not planned:
            continue
        if project is not None and key[0] != project:
            # R-4: another project's task (reached through a linked thread) gets no plan.
            out[Section.PLANNED_WRITES].extra.setdefault("foreign_project", []).extend(
                {"task": r["task"], "project": r["project"], "op": r["op"], "basis": r["basis"]}
                for r in planned
            )
            continue
        out[Section.PLANNED_WRITES].rows.extend(planned)

    # (b): one row per PR in the window, in PR order; a PR the read layer did not check is
    # undetermined, so a missing verdict never reads as "not released".
    for link in sorted(pr_links, key=lambda pl: pl.pr.ref):
        row = (releases or {}).get(link.pr.ref)
        out[Section.RELEASED].rows.append(
            dict(row)
            if row is not None
            else {
                "pr": link.pr.ref,
                "verdict": ReleaseVerdict.UNDETERMINED.value,
                "reason": "not checked",
            }
        )

    # (c) over every open thread, (d) over every task: neither is bounded by the window.
    def own(p: str) -> bool:
        return project is None or p == project

    for thread in sorted(open_threads, key=lambda t: (t.project, t.thread_id)):
        if not own(thread.project):
            continue
        ids = thread_task_ids(thread)
        if not ids:
            continue  # zero linked tasks is never a close candidate (msg-9524 advisory)
        linked = [tasks.get((thread.project, t)) for t in ids]
        if all(t is not None and t.status == COMPLETED for t in linked):
            out[Section.CLOSE_CANDIDATES].rows.append(
                {
                    "project": thread.project,
                    "thread_id": thread.thread_id,
                    "status": thread.status,
                    "owner": thread.owner,
                    "owner_kind": thread.owner_kind,
                    "settled_close_target": thread.settled_close_target,
                    "tasks": list(ids),
                }
            )
    for key in sorted(tasks):
        if not own(key[0]):
            continue
        task = tasks[key]
        stale = [
            b
            for b in task.blocked_by
            if (dep := tasks.get((task.project, b))) is not None and dep.status == COMPLETED
        ]
        if stale:
            out[Section.STALE_BLOCKED_BY].rows.append(
                {
                    "project": task.project,
                    "task_id": task.task_id,
                    "status": task.status,
                    "completed_blockers": stale,
                }
            )

    gaps = dict(incomplete or {})
    for section, needs in NEEDS.items():
        reasons = [f"{name}: {gaps[name]}" for name in sorted(needs) if name in gaps]
        if reasons:
            out[section] = SectionResult(complete=False, reasons=reasons)
    return out


def writeback_marker(pr: MergedPr) -> str:
    """The record line Slice 2 would have appended (v0.3 R-1). Mentions ``#<n>``, so once such a
    line is in the notes :func:`pr_mentioned` no longer lists the PR under (a')."""
    return f"[ledger-writeback {pr.ref} merged {pr.merged_at} base={pr.base}]"


def planned_writes(task: TaskInfo, missing: Iterable[MergedPr]) -> list[dict[str, Any]]:
    """What Slice 2 would have sent for one task, in send order. Data only: the magickit
    allowlist has no write tool
    (``tests/test_ledger_drift_reader.py::test_read_tools_stay_read_only``).

    v0.3 / v0.3.1 (human ruling B: ledger_drift stays read-only):

    * a ``not_started`` task gets one ``update_status`` to ``in_progress`` first (R-1 / R-2);
      never ``completed`` (R-3: a merge does not prove a task done);
    * each PR missing from the notes then gets one ``append_note`` with
      :func:`writeback_marker`. Its ``expected_status`` is ``in_progress`` when the status
      update precedes it (R-2: the value it would hold *if* that update succeeded), else the
      status read now.

    ``args`` mirror magickit's ``update_task`` / ``append_task_notes`` parameter names (the
    ``task.py`` of T-magickit-conditional-task-update-atomic-append-blocked-by-release).
    ``phase: ""`` asks magickit to resolve the phase from a task_id unique across phases
    (v0.3.1); a task_id present in several phases would be refused there. These args were
    compared with the tool signatures only, never sent: they are not verified to execute.
    """
    rows: list[dict[str, Any]] = []
    status = task.status
    if status == NOT_STARTED:
        rows.append(
            {
                "task": task.task_id,
                "project": task.project,
                "op": PlannedOp.UPDATE_STATUS.value,
                "args": {
                    "task_id": task.task_id,
                    "phase": "",
                    "project": task.project,
                    "status": IN_PROGRESS,
                    "expected_status": NOT_STARTED,
                },
                "basis": Section.NOT_STARTED.value,
            }
        )
        status = IN_PROGRESS
    for pr in missing:
        rows.append(
            {
                "task": task.task_id,
                "project": task.project,
                "op": PlannedOp.APPEND_NOTE.value,
                "args": {
                    "task_id": task.task_id,
                    "project": task.project,
                    "text": writeback_marker(pr),
                    "expected_status": status,
                },
                "basis": Section.PR_RECORD.value,
            }
        )
    return rows


def _unlinked(
    pr: MergedPr, reason: UnlinkedReason | None, detail: tuple[str, ...]
) -> dict[str, Any]:
    return {
        "pr": pr.ref,
        "merged_at": pr.merged_at,
        "reason": (reason or UnlinkedReason.NO_THREAD).value,
        "detail": list(detail),
    }
