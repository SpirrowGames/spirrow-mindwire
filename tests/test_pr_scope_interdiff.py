"""PR gate: objections outside the PR diff, and the round-2+ delta as an interdiff.

Regression for spirrow-magickit PR #131 (thread
``T-magickit-conditional-task-update-atomic-append-blocked-by-release``, msg-1919 / msg-1938). The
PR changed three files; the author took main in with merge commits; the round-2 and round-3
deltas (``prev..head``) then carried main's own changes (#130/#132, #133-#137), and the gate
kept REQUEST_CHANGES on ``web/stops.py``, ``core/stop_ledger_watch.py`` and ``config.py``.

Two fixes are pinned here:

* (2) the driver, not the model, takes objections whose ``where`` names only files outside the
  PR diff out of the verdict, lists them apart, and files each blocking one as an issue once;
* (1) the delta is the difference of the two PR diffs, so main's changes never appear in it.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path
from typing import Any

import pytest
from test_pr_review_driver import (
    _advisory_class,
    _blocking_class,
    _capture,
    _critique_with_objections,
    _FakeGitHub,
    _FakeLexora,
    _pr,
)

from spirrow_mindwire.github.client import (
    CiState,
    CiStatus,
    CompareFacts,
    GitHubHTTPError,
    PrRef,
    ReviewEvent,
)
from spirrow_mindwire.naysayer.interdiff import build_interdiff, unified_file_diff
from spirrow_mindwire.naysayer.pr_review import (
    _OBJECTIONS_SENTINEL,
    ModelVerdict,
    NaysayerPrReviewDriver,
    PrRoundContext,
)
from spirrow_mindwire.naysayer.pr_scope import (
    OUT_OF_SCOPE_ISSUE_LABEL,
    OUT_OF_SCOPE_ISSUE_MARKER,
    PrPaths,
    objection_fingerprint,
    objection_in_scope,
    pr_diff_paths,
    where_paths,
)

# The three files of PR #131, and the main-side files the gate objected to.
PR_FILES = (
    "src/magickit/mcp/tools/task.py",
    "tests/unit/test_task.py",
    "tests/unit/test_task_write_lock.py",
)
MAIN_FILES = (
    "src/magickit/web/stops.py",
    "src/magickit/core/stop_ledger_watch.py",
    "src/magickit/config.py",
)


def _pr_diff(paths: tuple[str, ...] = PR_FILES) -> str:
    return "".join(
        f"diff --git a/{p} b/{p}\n--- a/{p}\n+++ b/{p}\n@@ -1 +1 @@\n-a\n+b\n" for p in paths
    )


PR_PATHS = pr_diff_paths(_pr_diff())


# ── (2) the mechanical scope rule ───────────────────────────────────────────────────────────


def test_pr_diff_paths_reads_every_section_and_both_sides_of_a_rename() -> None:
    diff = _pr_diff() + (
        "diff --git a/old/n.py b/new/n.py\nsimilarity index 90%\n"
        "rename from old/n.py\nrename to new/n.py\n"
    )
    read = pr_diff_paths(diff)
    assert read.complete
    assert read.paths == frozenset({*PR_FILES, "old/n.py", "new/n.py"})


def test_an_unreadable_section_header_makes_the_file_set_unusable() -> None:
    read = pr_diff_paths(_pr_diff() + 'diff --git "a/sp ace.py" "b/sp ace.py"\n')
    assert not read.complete
    assert not read.usable
    # ... and with an unusable set, nothing is ever out of scope (fail-closed).
    assert objection_in_scope("src/magickit/web/stops.py:put_stops", read)


@pytest.mark.parametrize(
    ("where", "paths"),
    [
        ("src/magickit/web/stops.py:put_stops", ("src/magickit/web/stops.py",)),
        ("src/a.py:12 and docs/b.md#L3", ("src/a.py", "docs/b.md")),
        ("`./config.py` line 4", ("config.py",)),
        ("StopLedger.append in v1.2", ()),
        ("the lock ordering between the two writers", ()),
        ("msg-1938 objection 2", ()),
    ],
)
def test_where_paths(where: str, paths: tuple[str, ...]) -> None:
    assert where_paths(where) == paths


@pytest.mark.parametrize(
    ("where", "inside"),
    [
        # The three msg-1938 objections: main's files, not PR #131's.
        ("src/magickit/web/stops.py:put_stops", False),
        ("src/magickit/core/stop_ledger_watch.py:discord_webhook_sender", False),
        ("src/magickit/config.py:stop_ledger_watch_interval_seconds", False),
        # Round 1's objections: the PR's own file.
        ("src/magickit/mcp/tools/task.py:_release_satisfied_dependencies_locked", True),
        # A shortened path still matches a PR file by its trailing segments.
        ("mcp/tools/task.py:update_task", True),
        ("task.py", True),
        # One PR file named alongside a non-PR file keeps the objection in scope.
        ("src/magickit/config.py via src/magickit/mcp/tools/task.py:42", True),
        # No path at all: fail-closed, in scope.
        ("the lock ordering between the two writers", True),
        ("", True),
    ],
)
def test_objection_in_scope(where: str, inside: bool) -> None:
    assert objection_in_scope(where, PR_PATHS) is inside


def test_fingerprint_ignores_line_numbers_and_case_but_not_the_place() -> None:
    a = objection_fingerprint("o/r", "correctness", "src/x.py:120 put_stops")
    assert a == objection_fingerprint("O/R", "Correctness", "src/x.py:123  put_stops")
    assert objection_fingerprint("o/r", "c", "src/x.py:put_stops") == objection_fingerprint(
        "o/r", "c", "src/x.py:130 put_stops"
    )
    assert a != objection_fingerprint("o/r", "correctness", "src/y.py:120 put_stops")
    assert a != objection_fingerprint("o/r", "edge-case", "src/x.py:120 put_stops")


# ── (2) through the driver ───────────────────────────────────────────────────────────────────


def _element(cls: str, where: str, evidence: str = "it breaks") -> dict[str, Any]:
    return {
        "class": cls,
        "where": where,
        "evidence": evidence,
        "fix_min": "guard it",
        "fix_cut": "none: required",
        "fix_weight": "small",
    }


def _review(
    elements: list[dict[str, Any]] | None,
    *,
    verdict: ModelVerdict = ModelVerdict.REQUEST_CHANGES,
    github: _FakeGitHub | None = None,
    diff: str | None = None,
) -> tuple[Any, _FakeGitHub, list[str]]:
    payload = None if elements is None else json.dumps(elements)
    critique = _critique_with_objections(verdict, payload)
    gh = github or _FakeGitHub(
        diff=diff if diff is not None else _pr_diff(),
        ci=CiStatus(CiState.SUCCESS, "1816070cefcb", []),
    )
    posted, post = _capture()
    driver = NaysayerPrReviewDriver(lexora=_FakeLexora(content=critique), github=gh)
    outcome = asyncio.run(driver.review(_pr(), post_critique=post))
    return outcome, gh, posted


def test_msg_1938_shape_out_of_scope_only_is_approve_and_each_is_filed_once() -> None:
    blocking = _blocking_class()
    elements = [
        _element(blocking, "src/magickit/web/stops.py:put_stops"),
        _element(blocking, "src/magickit/core/stop_ledger_watch.py:discord_webhook_sender"),
        _element(_advisory_class(), "src/magickit/config.py:stop_ledger_watch_interval_seconds"),
    ]
    outcome, gh, posted = _review(elements)

    assert outcome.verdict is ReviewEvent.APPROVE
    assert gh.submitted[-1][1] is ReviewEvent.APPROVE
    body = posted[-1]
    assert "<!-- mindwire:note I-out-of-scope -->" in body
    assert "範囲外（既存コード）" in body  # noqa: RUF001
    assert "Gate verdict APPROVE" in body
    # Two blocking objections → two issues; the advisory one is listed, not filed.
    created = gh.created_issues or []
    assert len(created) == 2
    assert all(labels == (OUT_OF_SCOPE_ISSUE_LABEL,) for _t, _b, labels in created)
    assert all(OUT_OF_SCOPE_ISSUE_MARKER in b for _t, b, _l in created)
    assert "stops.py" in created[0][0]
    assert "advisory, not filed" in body
    assert "filed as spirrowgames/spirrow-mindwire#100" in body
    # No D note: the derived verdict is taken over the in-scope objections, like the gate's.
    assert "<!-- mindwire:note D-divergence -->" not in body

    # Next round, same findings (line numbers moved): no new issue, the note names the old one.
    moved = [dict(e, where=e["where"].replace(":put_stops", ":130 put_stops")) for e in elements]
    _outcome, gh2, posted2 = _review(moved, github=gh)
    assert len(gh2.created_issues or []) == 2
    assert "already filed as spirrowgames/spirrow-mindwire#101" in posted2[-1]


def test_an_in_scope_blocking_objection_still_blocks_and_the_rest_is_still_filed() -> None:
    blocking = _blocking_class()
    outcome, gh, posted = _review(
        [
            _element(blocking, "src/magickit/mcp/tools/task.py:_release_satisfied"),
            _element(blocking, "src/magickit/web/stops.py:put_stops"),
        ]
    )
    assert outcome.verdict is ReviewEvent.REQUEST_CHANGES
    assert "Gate verdict APPROVE" not in posted[-1]
    assert len(gh.created_issues or []) == 1


def test_an_unreadable_where_is_in_scope_and_blocks() -> None:
    outcome, gh, posted = _review([_element(_blocking_class(), "the lock ordering")])
    assert outcome.verdict is ReviewEvent.REQUEST_CHANGES
    assert "I-out-of-scope" not in posted[-1]
    assert not gh.created_issues


@pytest.mark.parametrize(
    "elements",
    [
        None,  # no objection block: MISSING, nothing can be classified
        [],  # model RC with no objection recorded
    ],
)
def test_without_out_of_scope_objections_the_verdict_is_the_models(
    elements: list[dict[str, Any]] | None,
) -> None:
    outcome, gh, _posted = _review(elements)
    assert outcome.verdict is ReviewEvent.REQUEST_CHANGES
    assert not gh.created_issues


def test_an_unparseable_model_verdict_is_never_cleared() -> None:
    outcome, _gh, posted = _review(
        [_element(_blocking_class(), "src/magickit/web/stops.py:put_stops")],
        verdict=ModelVerdict.UNPARSEABLE,
    )
    assert outcome.verdict is ReviewEvent.REQUEST_CHANGES
    assert "I-out-of-scope" in posted[-1]  # still listed apart


def test_an_issue_write_that_fails_does_not_touch_the_verdict() -> None:
    class _NoIssues(_FakeGitHub):
        async def create_issue(
            self, owner: str, repo: str, *, title: str, body: str, labels: tuple[str, ...] = ()
        ) -> int:
            raise GitHubHTTPError("forbidden", status_code=403)

    gh = _NoIssues(diff=_pr_diff(), ci=CiStatus(CiState.SUCCESS, "1816070cefcb", []))
    outcome, _gh, posted = _review(
        [_element(_blocking_class(), "src/magickit/web/stops.py:put_stops")], github=gh
    )
    assert outcome.verdict is ReviewEvent.APPROVE
    assert "issue not filed (error)" in posted[-1]


def test_the_body_records_how_the_round_was_scoped() -> None:
    _outcome, _gh, posted = _review([])
    assert "Review scope: round 1, whole PR" in posted[-1]
    assert "<!-- mindwire:review-scope round=1 scope=full method=- -->" in posted[-1]


def test_previous_objections_outside_the_pr_are_not_carried_over() -> None:
    prior_block = json.dumps(
        [
            _element(_blocking_class(), "src/magickit/web/stops.py:put_stops"),
            _element(_blocking_class(), "src/magickit/mcp/tools/task.py:update_task"),
        ]
    )
    prior = (
        f"critique\n\n{_OBJECTIONS_SENTINEL}\n{prior_block}\n\nVERDICT: REQUEST_CHANGES\n\n"
        f"<!-- mindwire:verdict head_sha={'8' * 40} event=REQUEST_CHANGES -->"
    )
    context = PrRoundContext(
        3, "delta", prev_sha="8" * 40, delta="+d", prior_review=prior, pr_paths=PR_PATHS
    )
    rendered = context.render()
    assert "update_task" in rendered
    assert "withdrawn by the driver" in rendered
    # The withdrawn one survives only inside the withdrawal note, never in the objections block.
    block = rendered.split("withdrawn by the driver", 1)[1]
    assert "put_stops" not in block.split("]", 1)[1]


# ── (1) the interdiff, on a real repository shaped like PR #131 ─────────────────────────────


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(repo), *args], capture_output=True, text=True, check=True
    ).stdout.strip()


def _commit(repo: Path, files: dict[str, str], message: str) -> str:
    for path, content in files.items():
        target = repo / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8", newline="\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", message)
    return _git(repo, "rev-parse", "HEAD")


class _RepoGitHub:
    """The compare / contents reads ``_round_context`` makes, answered from a local repo."""

    def __init__(self, repo: Path) -> None:
        self.repo = repo

    async def fetch_compare_status(self, owner: str, repo: str, base: str, head: str) -> str:
        ancestor = subprocess.run(
            ["git", "-C", str(self.repo), "merge-base", "--is-ancestor", base, head],
            check=False,
        )
        return "ahead" if ancestor.returncode == 0 else "diverged"

    async def fetch_compare_facts(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> CompareFacts:
        merge_base = _git(self.repo, "merge-base", base_ref, head_sha)
        names = _git(self.repo, "diff", "--name-only", merge_base, head_sha).splitlines()
        return CompareFacts("ahead", merge_base, tuple(names), True)

    async def fetch_file_at(self, pr: PrRef, *, path: str, ref: str) -> str | None:
        shown = subprocess.run(
            ["git", "-C", str(self.repo), "show", f"{ref}:{path}"],
            capture_output=True,
            check=False,
        )
        return shown.stdout.decode("utf-8") if shown.returncode == 0 else None


def _round3_context(repo: Path, prev: str, head: str) -> PrRoundContext:
    prior = (
        f"critique\n\n{_OBJECTIONS_SENTINEL}\n[]\n\nVERDICT: REQUEST_CHANGES\n\n"
        f"<!-- mindwire:verdict head_sha={prev} event=REQUEST_CHANGES -->"
    )

    async def read() -> list[tuple[str, str]]:
        return [("gate", prior)]

    driver = NaysayerPrReviewDriver.__new__(NaysayerPrReviewDriver)
    driver._github = _RepoGitHub(repo)  # type: ignore[assignment]
    return asyncio.run(
        driver._round_context(PrRef("o", "r", 131), head, read, base_ref="main", pr_paths=PR_PATHS)
    )


@pytest.fixture
def pr131(tmp_path: Path) -> dict[str, Any]:
    """main → feature (3 files) → main moves (3 other files) → feature merges main."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    base = {p: f"{p} base\nline 2\nline 3\n" for p in (*PR_FILES, *MAIN_FILES)}
    _commit(repo, base, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    prev = _commit(repo, {p: f"{p} pr v1\nline 2\nline 3\n" for p in PR_FILES}, "PR round 2")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, {p: f"{p} main change\nline 2\nline 3\n" for p in MAIN_FILES}, "#133-#137")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-edit", "main")
    return {"repo": repo, "prev": prev, "merged": _git(repo, "rev-parse", "HEAD")}


def test_the_commit_range_carries_main_and_the_interdiff_does_not(pr131: dict[str, Any]) -> None:
    repo: Path = pr131["repo"]
    # What the gate used to send: prev..head holds main's three files.
    old_delta = _git(repo, "diff", "--name-only", pr131["prev"], pr131["merged"]).splitlines()
    assert sorted(old_delta) == sorted(MAIN_FILES)

    # A merge alone does not change the PR diff: no delta, so the whole PR is reviewed.
    merged_only = _round3_context(repo, pr131["prev"], pr131["merged"])
    assert merged_only.scope == "full-fallback"
    assert merged_only.fallback_reason == "no change to the PR diff since the previous review"

    # Then the author changes one PR file: the delta is that change, and nothing of main's.
    head = _commit(repo, {PR_FILES[0]: f"{PR_FILES[0]} pr v2\nline 2\nline 3\n"}, "PR round 3 fix")
    context = _round3_context(repo, pr131["prev"], head)
    assert (context.scope, context.method) == ("delta", "interdiff")
    assert f"diff --git a/{PR_FILES[0]} b/{PR_FILES[0]}" in context.delta
    assert "-src/magickit/mcp/tools/task.py pr v1" in context.delta
    assert "+src/magickit/mcp/tools/task.py pr v2" in context.delta
    for path in (*MAIN_FILES, *PR_FILES[1:]):
        assert path not in context.delta
    assert "Review scope: round 2, delta by interdiff" in context.meta_line()


def test_main_changing_a_pr_file_cleanly_is_carried_not_reported(tmp_path: Path) -> None:
    """main edits line 3 of a PR file; the PR edits line 1. The interdiff shows only the PR's
    own new change, because the previous PR patch is applied onto the new base first."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "config", "user.email", "t@example.invalid")
    _git(repo, "config", "user.name", "t")
    path = PR_FILES[0]
    _commit(repo, {path: "one\ntwo\nthree\nfour\nfive\nsix\nseven\n"}, "base")
    _git(repo, "checkout", "-q", "-b", "feature")
    prev = _commit(repo, {path: "ONE\ntwo\nthree\nfour\nfive\nsix\nseven\n"}, "pr")
    _git(repo, "checkout", "-q", "main")
    _commit(repo, {path: "one\ntwo\nthree\nfour\nfive\nsix\nSEVEN\n"}, "main")
    _git(repo, "checkout", "-q", "feature")
    _git(repo, "merge", "-q", "--no-edit", "main")
    head = _commit(repo, {path: "ONE\nTWO\nthree\nfour\nfive\nsix\nSEVEN\n"}, "pr fix")
    context = _round3_context(repo, prev, head)
    assert context.scope == "delta"
    assert "-two\n+TWO" in context.delta
    assert "SEVEN" not in context.delta.replace(" SEVEN", "")  # context line only, never +/-
    assert "+SEVEN" not in context.delta and "-seven" not in context.delta


def test_a_previous_patch_that_does_not_apply_falls_back_to_the_whole_pr() -> None:
    files = {
        ("a.py", "mb1"): "x\n",
        ("a.py", "prev"): "y\n",  # the PR changed x → y
        ("a.py", "mb2"): "z\n",  # main changed the same line x → z: a conflict
        ("a.py", "head"): "y\n",
    }

    async def read_at(path: str, ref: str) -> str | None:
        return files.get((path, ref))

    built = asyncio.run(
        build_interdiff(
            read_at,
            prev_base="mb1",
            prev_head="prev",
            now_base="mb2",
            now_head="head",
            prev_paths=["a.py"],
            now_paths=["a.py"],
        )
    )
    assert built.text is None
    assert built.reason.startswith("patch-does-not-apply")


PREV = "8bf633e" + "0" * 33


def test_round_context_reports_the_fallback_when_the_patch_does_not_apply() -> None:
    gh = _FakeGitHub(diff=_pr_diff(("a.py",)), ci=CiStatus(CiState.SUCCESS, "head", []))
    gh.compare_facts = {
        PREV: CompareFacts("ahead", "mb1", ("a.py",), True),
        "head": CompareFacts("ahead", "mb2", ("a.py",), True),
    }
    gh._files.update({("a.py", "mb1"): "x\n", ("a.py", "prev"): "y\n", ("a.py", "mb2"): "z\n"})
    gh._files[("a.py", "head")] = "y\n"
    prior = (
        f"c\n\n{_OBJECTIONS_SENTINEL}\n[]\n\nVERDICT: REQUEST_CHANGES\n\n"
        f"<!-- mindwire:verdict head_sha={PREV} event=REQUEST_CHANGES -->"
    )

    async def read() -> list[tuple[str, str]]:
        return [("gate", prior)]

    driver = NaysayerPrReviewDriver(lexora=_FakeLexora(content="x"), github=gh)
    context = asyncio.run(driver._round_context(_pr(), "head", read, base_ref="main"))
    assert context.scope == "full-fallback"
    assert context.fallback_reason.startswith("patch-does-not-apply")
    assert context.render() == ""  # the whole PR, nothing narrowed
    assert "fallback: patch-does-not-apply" in context.meta_line()


def test_too_many_files_falls_back() -> None:
    async def read_at(path: str, ref: str) -> str | None:
        return None

    built = asyncio.run(
        build_interdiff(
            read_at,
            prev_base="a",
            prev_head="b",
            now_base="a",
            now_head="c",
            prev_paths=[f"f{i}.py" for i in range(3)],
            now_paths=[],
            max_files=2,
        )
    )
    assert built.text is None and built.reason.startswith("too-many-files")


def test_unified_file_diff_marks_added_and_deleted_files() -> None:
    assert "new file mode" in unified_file_diff("n.py", None, "a\n")
    assert "deleted file mode" in unified_file_diff("n.py", "a\n", None)
    assert unified_file_diff("n.py", "a\n", "a\n") == ""
    assert pr_diff_paths(unified_file_diff("d/n.py", "a\n", "b\n")).paths == frozenset({"d/n.py"})


def test_pr_paths_type_is_shared() -> None:
    assert isinstance(PR_PATHS, PrPaths)
