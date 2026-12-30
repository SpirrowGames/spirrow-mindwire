"""What the final check puts in front of the model (T-pr-gate-cap-final-closure-check)."""

from __future__ import annotations

from dataclasses import dataclass

from spirrow_mindwire.naysayer import final_check as fc
from spirrow_mindwire.naysayer.final_check_material import (
    FINAL_CHECK_INSTRUCTIONS,
    FINAL_CHECK_PROMPT_MAX_BYTES,
    PARTIAL_REVIEW_MARK,
    build_prompt,
    ledger_refusal,
    open_objection_set,
    prompt_size_summary,
    split_hunks,
)


@dataclass
class _Obj:
    blocks: bool
    fix_min: str = ""
    fix_cut: str = ""
    evidence: str = "ev"


def test_objection_set_ids_follow_position_in_whole_block() -> None:
    got = open_objection_set(
        body="",
        round_number=6,
        objections=[_Obj(False), _Obj(True, fix_min="m"), _Obj(True, fix_cut="c")],
        partial=False,
    )
    assert got.refused is None
    assert [o.obj_id for o in got.objections] == ["Obj-6-2", "Obj-6-3"]


def test_objection_set_refusals() -> None:
    def refused(**kw: object) -> str | None:
        args: dict[str, object] = {
            "body": "",
            "round_number": 6,
            "objections": [],
            "partial": False,
        }
        args.update(kw)
        return open_objection_set(**args).refused  # type: ignore[arg-type]

    assert refused(body=PARTIAL_REVIEW_MARK) == fc.R_LAST_REVIEW_PARTIAL
    assert refused(objections=None) == fc.R_LEDGER_UNREADABLE
    assert refused(objections=[_Obj(False)]) == fc.R_EMPTY_SET_UNEXPLAINED
    assert refused(objections=[_Obj(True, fix_cut="none: no cut")]) == fc.R_FIX_OPTION_MISSING


def test_ledger_refusal() -> None:
    assert ledger_refusal(None) == fc.R_LEDGER_UNREADABLE
    assert ledger_refusal("x [ledger omitted: over budget]") == fc.R_LEDGER_OVER_BUDGET
    assert ledger_refusal("ok") is None


def test_prompt_over_budget_is_refused() -> None:
    objs = [fc.OpenObjection("Obj-6-1", "m", "")]
    big = "+" + "あ" * (FINAL_CHECK_PROMPT_MAX_BYTES // 3 + 10)  # 3 UTF-8 bytes per char
    assert (
        build_prompt(pr_slug="o/r#7", ledger="", objections=objs, evidence={}, hunks=[("H1", big)])
        == fc.R_PROMPT_OVER_BUDGET
    )
    ok = build_prompt(pr_slug="o/r#7", ledger="L", objections=objs, evidence={},
                      hunks=[("H1", "+x")])  # fmt: skip
    assert isinstance(ok, tuple) and "Obj-6-1" in ok[1] and "### H1" in ok[1]


def test_split_hunks_keeps_removed_dashdash_lines() -> None:
    text = "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1,2 +1,1 @@\n--- old\n+new\n"
    hunks, hunkless = split_hunks(text)
    assert [r for r, _ in hunks] == ["H1"] and "--- old" in hunks[0][1] and hunkless == []


def test_split_hunks_reports_hunkless_file() -> None:
    hunks, hunkless = split_hunks("diff --git a/a b/a\n--- /dev/null\n+++ b/a\n")
    assert hunks == [] and hunkless == ["a"]


def test_split_hunks_numbers_across_files() -> None:
    text = (
        "diff --git a/a b/a\n--- a/a\n+++ b/a\n@@ -1 +1 @@\n-x\n+y\n@@ -9 +9 @@\n-p\n+q\n"
        "diff --git a/b b/b\n--- a/b\n+++ b/b\n@@ -1 +1 @@\n-1\n+2\n"
    )
    hunks, _ = split_hunks(text)
    assert [r for r, _ in hunks] == ["H1", "H2", "H3"] and hunks[2][1].startswith("file: b")


def test_prompt_size_summary_total_matches_budget_count() -> None:
    """v12/v13 §2(b): the recorded total is the same count build_prompt compares to the cap."""
    objs = [fc.OpenObjection("Obj-6-1", "m", "c")]
    hunks = [("H1", "+あ"), ("H2", "-x")]
    kw = {"pr_slug": "o/r#7", "ledger": "led", "objections": objs, "evidence": {"Obj-6-1": "e"}}
    built = build_prompt(hunks=hunks, **kw)  # type: ignore[arg-type]
    assert isinstance(built, tuple)
    total = len(built[0].encode("utf-8")) + len(built[1].encode("utf-8"))
    summary = prompt_size_summary(hunks=hunks, **kw)  # type: ignore[arg-type]
    assert f"total={total} " in summary and "(n=2)" in summary and "ledger=3 " in summary
    assert f"instructions={len(FINAL_CHECK_INSTRUCTIONS.encode())} " in summary
