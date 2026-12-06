"""ledger_drift core: linking, the five sections, and the result-file freshness contract.

T-ledger-writeback-on-merge-and-thread-close-on-task-done, design v0.3 (msg-9524 / msg-9526).
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from spirrow_mindwire.ledger_drift.detect import (
    MergedPr,
    Section,
    SectionResult,
    TaskInfo,
    ThreadInfo,
    UnlinkedReason,
    detect,
    link_pr,
    planned_writes,
    pr_mentioned,
    thread_task_ids,
)
from spirrow_mindwire.ledger_drift.result import (
    Freshness,
    build,
    digest_lines,
    judge,
    result_path,
    write_atomic,
)

P = "proj"
NOW = datetime(2026, 11, 17, 4, 0, tzinfo=UTC)


def _pr(number: int, body: str, project: str | None = P) -> MergedPr:
    return MergedPr(
        repo="o/r",
        number=number,
        merged_at="2026-11-10T00:00:00Z",
        base="develop",
        body=body,
        project=project,
    )


def _task(task_id: str, status: str, notes: str = "", blocked_by: tuple[str, ...] = ()) -> TaskInfo:
    return TaskInfo(project=P, task_id=task_id, status=status, notes=notes, blocked_by=blocked_by)


def _tasks(*items: TaskInfo) -> dict[tuple[str, str], TaskInfo]:
    return {(t.project, t.task_id): t for t in items}


def _thread(
    thread_id: str, *, tags: tuple[str, ...] = (), related: tuple[str, ...] = ()
) -> ThreadInfo:
    return ThreadInfo(
        project=P, thread_id=thread_id, status="active", tags=tags, related_tasks=related
    )


# --- linking -------------------------------------------------------------------------------


def test_related_tasks_win_over_tags() -> None:
    t = _thread("T-x", tags=("T1",), related=("T9",))
    assert thread_task_ids(t) == ("T9",)


def test_tags_must_match_exactly_and_thread_id_is_never_parsed() -> None:
    t = _thread("T-t232-phase-b", tags=("T243", "t5", "T12a", "phase-b", "T243"))
    assert thread_task_ids(t) == ("T243",)


def test_pr_mention_is_not_a_prefix_match() -> None:
    assert pr_mentioned("PR #52 merged", 52)
    assert not pr_mentioned("PR #520 merged", 52)
    assert not pr_mentioned("PR 52 merged", 52)


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("no line here", UnlinkedReason.NO_THREAD),
        ("Thread: T-a\nCloses-thread: other/T-b", UnlinkedReason.AMBIGUOUS),
    ],
)
def test_link_reasons_come_from_resolve_thread_link(body: str, reason: UnlinkedReason) -> None:
    assert link_pr(_pr(1, body)).reason is reason


def test_unqualified_thread_without_a_project_is_project_unknown() -> None:
    assert link_pr(_pr(1, "Thread: T-a", project=None)).reason is UnlinkedReason.PROJECT_UNKNOWN


def test_qualified_thread_resolves_in_its_own_project() -> None:
    assert link_pr(_pr(1, "Thread: other/T-a")).thread_key == ("other", "T-a")


# --- sections ------------------------------------------------------------------------------


def _run(
    prs: list[MergedPr],
    threads: Mapping[tuple[str, str], ThreadInfo | None],
    open_threads: Iterable[ThreadInfo] = (),
    tasks: Mapping[tuple[str, str], TaskInfo] | None = None,
    incomplete: Mapping[str, str] | None = None,
) -> dict[Section, SectionResult]:
    return detect(
        prs=[link_pr(p) for p in prs],
        threads=threads,
        open_threads=open_threads,
        tasks=tasks or {},
        incomplete=incomplete,
    )


def test_a_and_a_prime() -> None:
    th = _thread("T-a", tags=("T243",))
    tasks = _tasks(_task("T243", "not_started", notes="PR #517 merged"))
    out = _run([_pr(517, "Thread: T-a"), _pr(518, "Thread: T-a")], {(P, "T-a"): th}, tasks=tasks)
    a = out[Section.NOT_STARTED].rows
    assert [r["task_id"] for r in a] == ["T243"]
    assert a[0]["prs"] == ["o/r#517", "o/r#518"]
    assert out[Section.PR_RECORD].rows[0]["prs_not_in_notes"] == ["o/r#518"]


def test_a_prime_ignores_status() -> None:
    th = _thread("T-a", tags=("T1",))
    out = _run([_pr(5, "Thread: T-a")], {(P, "T-a"): th}, tasks=_tasks(_task("T1", "in_progress")))
    assert out[Section.NOT_STARTED].rows == []
    assert out[Section.PR_RECORD].rows[0]["status"] == "in_progress"


def test_multiple_candidates_are_all_listed_and_flagged() -> None:
    th = _thread("T-a", tags=("T1", "T2"))
    tasks = _tasks(_task("T1", "not_started"), _task("T2", "not_started"))
    rows = _run([_pr(5, "Thread: T-a")], {(P, "T-a"): th}, tasks=tasks)[Section.NOT_STARTED].rows
    assert [(r["task_id"], r["multiple_candidates"]) for r in rows] == [("T1", True), ("T2", True)]


def test_unlinked_reasons() -> None:
    threads = {
        (P, "T-gone"): None,
        (P, "T-empty"): _thread("T-empty"),
        (P, "T-x"): _thread("T-x", tags=("T7",)),
    }
    out = _run(
        [
            _pr(1, "nothing"),
            _pr(2, "Thread: T-gone"),
            _pr(3, "Thread: T-empty"),
            _pr(4, "Thread: T-x"),
        ],
        threads,
    )
    reasons = {r["pr"]: r["reason"] for r in out[Section.UNLINKED_PRS].rows}
    assert reasons == {
        "o/r#1": "no-thread",
        "o/r#2": "thread-not-found",
        "o/r#3": "thread-has-no-task",
        "o/r#4": "task-not-in-ledger",
    }


def test_close_candidates_need_at_least_one_task_all_completed() -> None:
    open_threads = [
        _thread("T-done", tags=("T1",)),
        _thread("T-half", tags=("T1", "T2")),
        _thread("T-none"),
        _thread("T-missing", tags=("T99",)),
    ]
    tasks = _tasks(_task("T1", "completed"), _task("T2", "in_progress"))
    rows = _run([], {}, open_threads, tasks)[Section.CLOSE_CANDIDATES].rows
    assert [r["thread_id"] for r in rows] == ["T-done"]


def test_close_candidates_are_not_bounded_by_the_pr_window() -> None:
    # No PR at all in the window: the long-idle thread is still found (msg-9526 Obj-2-1).
    rows = _run([], {}, [_thread("T-old", tags=("T224",))], _tasks(_task("T224", "completed")))
    assert rows[Section.CLOSE_CANDIDATES].rows[0]["thread_id"] == "T-old"


def test_stale_blocked_by_over_the_whole_ledger() -> None:
    tasks = _tasks(
        _task("T190", "completed"),
        _task("T191", "not_started", blocked_by=("T190", "T300")),
        _task("T300", "in_progress"),
    )
    rows = _run([], {}, [], tasks)[Section.STALE_BLOCKED_BY].rows
    assert rows == [
        {"project": P, "task_id": "T191", "status": "not_started", "completed_blockers": ["T190"]}
    ]


def test_incomplete_input_blanks_only_the_sections_that_need_it() -> None:
    tasks = _tasks(_task("T1", "completed"), _task("T2", "x", blocked_by=("T1",)))
    out = _run([], {}, [], tasks, incomplete={"open_threads": "page 3 failed"})
    assert out[Section.CLOSE_CANDIDATES].as_dict() == {
        "complete": False,
        "incomplete_reasons": ["open_threads: page 3 failed"],
    }
    assert "count" not in out[Section.CLOSE_CANDIDATES].as_dict()
    assert out[Section.STALE_BLOCKED_BY].as_dict()["count"] == 1


# --- planned writes (T-ledger-writeback-after-conditional-update v0.3 / v0.3.1) -------------


def test_planned_writes_order_and_values_for_a_and_a_prime() -> None:
    out = _run(
        [_pr(518, "Thread: T-a")],
        {(P, "T-a"): _thread("T-a", tags=("T243",))},
        tasks=_tasks(_task("T243", "not_started")),
    )
    assert out[Section.PLANNED_WRITES].rows == [
        {
            "task": "T243",
            "project": P,
            "op": "update_status",
            "args": {
                "task_id": "T243",
                "phase": "",
                "project": P,
                "status": "in_progress",
                "expected_status": "not_started",
            },
            "basis": "not_started",
        },
        {
            "task": "T243",
            "project": P,
            "op": "append_note",
            "args": {
                "task_id": "T243",
                "project": P,
                "text": "[ledger-writeback o/r#518 merged 2026-11-10T00:00:00Z base=develop]",
                # R-2: the value it would hold after the preceding status update.
                "expected_status": "in_progress",
            },
            "basis": "pr_record",
        },
    ]


def test_planned_append_keeps_the_read_status_and_never_completes() -> None:
    task = _task("T1", "completed")
    rows = planned_writes(task, [_pr(9, ""), _pr(10, "")])
    assert [r["op"] for r in rows] == ["append_note", "append_note"]
    assert {r["args"]["expected_status"] for r in rows} == {"completed"}
    for status in ("not_started", "in_progress", "blocked", "completed"):
        for row in planned_writes(_task("T", status), [_pr(9, "")]):
            # R-3: no plan ever moves a task to completed or touches blocked_by.
            assert row["args"].get("status") in (None, "in_progress")
            assert set(row["args"]) <= {
                "task_id",
                "phase",
                "project",
                "status",
                "expected_status",
                "text",
            }


def test_recorded_pr_gets_status_update_only() -> None:
    task = _task("T243", "not_started", notes="done in #518")
    out = _run(
        [_pr(518, "Thread: T-a")], {(P, "T-a"): _thread("T-a", tags=("T243",))}, tasks=_tasks(task)
    )
    assert [r["op"] for r in out[Section.PLANNED_WRITES].rows] == ["update_status"]


def test_marker_line_stops_the_a_prime_candidate() -> None:
    pr = _pr(518, "Thread: T-a")
    rows = planned_writes(_task("T1", "in_progress"), [pr])
    notes = rows[0]["args"]["text"]
    out = _run(
        [pr],
        {(P, "T-a"): _thread("T-a", tags=("T1",))},
        tasks=_tasks(_task("T1", "in_progress", notes=notes)),
    )
    assert out[Section.PLANNED_WRITES].rows == []


def test_foreign_project_task_is_listed_not_planned() -> None:
    foreign = TaskInfo(project="other", task_id="T5", status="not_started")
    th = ThreadInfo(project="other", thread_id="T-x", status="active", tags=("T5",))
    out = detect(
        prs=[link_pr(_pr(517, "Thread: other/T-x"))],
        threads={("other", "T-x"): th},
        open_threads=[],
        tasks={("other", "T5"): foreign},
        project=P,
    )
    body = out[Section.PLANNED_WRITES].as_dict()
    assert body["count"] == 0 and body["rows"] == []
    assert body["foreign_project"] == [
        {"task": "T5", "project": "other", "op": "update_status", "basis": "not_started"},
        {"task": "T5", "project": "other", "op": "append_note", "basis": "pr_record"},
    ]


def test_incomplete_planned_writes_carry_no_rows_and_no_side_list() -> None:
    out = _run(
        [_pr(517, "Thread: T-a")],
        {(P, "T-a"): _thread("T-a", tags=("T1",))},
        tasks=_tasks(_task("T1", "not_started")),
        incomplete={"tasks": "down"},
    )
    assert out[Section.PLANNED_WRITES].as_dict() == {
        "complete": False,
        "incomplete_reasons": ["tasks: down"],
    }


def test_released_row_per_pr_and_unchecked_is_undetermined() -> None:
    out = _run([_pr(2, "x"), _pr(1, "y")], {})
    assert out[Section.RELEASED].rows == [
        {"pr": "o/r#1", "verdict": "undetermined", "reason": "not checked"},
        {"pr": "o/r#2", "verdict": "undetermined", "reason": "not checked"},
    ]


def test_digest_lists_the_new_sections(tmp_path: Path) -> None:
    lines = digest_lines(judge(_write(tmp_path, NOW), now=NOW, stale_after=timedelta(hours=1)))
    assert any(line.startswith("  書き込み予定") for line in lines)
    assert any(line.startswith("  (b) ") for line in lines)


# --- result file ---------------------------------------------------------------------------


def _write(tmp_path: Path, generated_at: datetime, **incomplete: str) -> Path:
    path = result_path(tmp_path, P)
    sections = _run([], {}, [], {}, incomplete=incomplete)
    write_atomic(
        path,
        build(
            project=P,
            generated_at=generated_at,
            since=generated_at - timedelta(days=30),
            until=generated_at,
            sections=sections,
        ),
    )
    return path


def test_result_path_rejects_a_path_like_project(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        result_path(tmp_path, "../x")


def test_missing_file_is_missing(tmp_path: Path) -> None:
    judged = judge(result_path(tmp_path, P), now=NOW, stale_after=timedelta(minutes=30))
    assert judged.freshness is Freshness.MISSING
    assert digest_lines(judged) == ["台帳のずれ: 未生成"]


def test_fresh_then_stale(tmp_path: Path) -> None:
    path = _write(tmp_path, NOW - timedelta(minutes=10))
    fresh = judge(path, now=NOW, stale_after=timedelta(minutes=30))
    assert fresh.freshness is Freshness.FRESH
    stale = judge(path, now=NOW + timedelta(hours=3), stale_after=timedelta(minutes=30))
    assert stale.freshness is Freshness.STALE
    assert stale.payload["window"]["applies_to"] == [
        "not_started",
        "planned_writes",
        "pr_record",
        "released",
        "unlinked_prs",
    ]
    heading = digest_lines(stale)[0]
    assert heading.startswith("台帳のずれ: 古い結果 (") and "参考値" in heading


def test_incomplete_sections_are_reported(tmp_path: Path) -> None:
    path = _write(tmp_path, NOW, prs="page 2 failed")
    judged = judge(path, now=NOW, stale_after=timedelta(minutes=30))
    assert set(judged.incomplete_sections()) == {
        "not_started",
        "pr_record",
        "unlinked_prs",
        "planned_writes",
        "released",
    }
    assert any("不完全: prs: page 2 failed" in line for line in digest_lines(judged))


def test_garbage_file_is_unreadable_not_fresh(tmp_path: Path) -> None:
    path = result_path(tmp_path, P)
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"generated_at": NOW.isoformat()}), encoding="utf-8")
    assert judge(path, now=NOW, stale_after=timedelta(minutes=30)).freshness is Freshness.UNREADABLE


def test_invalid_utf8_is_unreadable_not_a_crash(tmp_path: Path) -> None:
    """PR #585 gate objection 4: corrupt bytes are UNREADABLE, and the digest says so."""
    path = result_path(tmp_path, P)
    path.parent.mkdir(parents=True)
    path.write_bytes(b'{"schema": "' + bytes([0xFF, 0xFE]) + b" broken")
    judged = judge(path, now=NOW, stale_after=timedelta(minutes=30))
    assert judged.freshness is Freshness.UNREADABLE
    assert "UnicodeDecodeError" in judged.error
    assert digest_lines(judged)[0].startswith("台帳のずれ: 読めない結果 (")


def test_report_project_scopes_close_candidates_and_blockers() -> None:
    """PR #585 gate objection 3: another project's tasks, loaded for PR resolution, never
    enter (c) / (d) of this project's report."""
    other = TaskInfo(project="other", task_id="T9", status="x", blocked_by=("T8",))
    tasks = _tasks(_task("T1", "completed"), _task("T2", "x", blocked_by=("T1",)))
    tasks |= {("other", "T8"): TaskInfo(project="other", task_id="T8", status="completed")}
    tasks |= {("other", "T9"): other}
    foreign_thread = ThreadInfo(project="other", thread_id="T-o", status="active", tags=("T8",))
    out = detect(prs=[], threads={}, open_threads=[foreign_thread], tasks=tasks, project=P)
    assert [r["task_id"] for r in out[Section.STALE_BLOCKED_BY].rows] == ["T2"]
    assert out[Section.CLOSE_CANDIDATES].rows == []


def test_write_leaves_no_temp_file(tmp_path: Path) -> None:
    path = _write(tmp_path, NOW)
    assert [p.name for p in path.parent.iterdir()] == [f"{P}.json"]
