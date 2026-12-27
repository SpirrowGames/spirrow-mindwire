"""What the final check puts in front of the model (T-pr-gate-cap-final-closure-check).

Pure functions; the PR gate (:mod:`.pr_review`) reads GitHub and hands the results here.

* :func:`open_objection_set` — the open blocking objections of the last verdict review L, or
  the reason the set cannot be called complete (design v2 §2, v3 §2).
* :func:`split_hunks` — the interdiff cut into ``H1..Hn`` (v2 §4).
* :func:`build_prompt` — instructions + ledger + objections + hunks, and the whole prompt's
  UTF-8 size against :data:`FINAL_CHECK_PROMPT_MAX_BYTES`, never cut (v3 §3).
"""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

from .final_check import (
    R_EMPTY_SET_UNEXPLAINED,
    R_FIX_OPTION_MISSING,
    R_IDS_INVALID,
    R_LAST_REVIEW_PARTIAL,
    R_LEDGER_OVER_BUDGET,
    R_LEDGER_UNREADABLE,
    R_PROMPT_OVER_BUDGET,
    OpenObjection,
)

#: The model's input limit for the whole final-check prompt, in UTF-8 bytes (v3 §3). A fixed
#: value, not a config knob: it bounds the model's input, not money.
FINAL_CHECK_PROMPT_MAX_BYTES = 160_000

#: The opening the gate puts on a review whose diff was cut (``render_gate_notice``).
PARTIAL_REVIEW_MARK = "**Partial review — diff exceeded the review cap.**"
OVER_BUDGET_MARK = "[ledger omitted: over budget]"


@dataclass(frozen=True)
class ObjectionSet:
    objections: tuple[OpenObjection, ...]
    evidence: dict[str, str]  # obj_id → the gate's evidence (for the decision card)
    refused: str | None = None  # a reason code when the set is not complete


def open_objection_set(
    *, body: str, round_number: int, objections: Sequence[Any] | None, partial: bool
) -> ObjectionSet:
    """Build the set from L's parsed objections (``None`` = the block could not be read).

    ``objections`` are :class:`~.pr_review.Objection` (duck-typed: ``blocks``, ``fix_min``,
    ``fix_cut``, ``evidence``). Ids are ``Obj-<round>-<n>``, n the 1-based position in L's whole
    block, the id the author's PR body answers. Pinned by
    tests/test_final_check_material.py::test_objection_set_*.
    """
    if partial or PARTIAL_REVIEW_MARK in body:
        return ObjectionSet((), {}, R_LAST_REVIEW_PARTIAL)
    if objections is None:
        return ObjectionSet((), {}, R_LEDGER_UNREADABLE)
    out: list[OpenObjection] = []
    evidence: dict[str, str] = {}
    for n, obj in enumerate(objections, start=1):
        if not getattr(obj, "blocks", False):
            continue
        obj_id = f"Obj-{round_number}-{n}"
        item = OpenObjection(obj_id, str(obj.fix_min or ""), str(obj.fix_cut or ""))
        if not item.min_usable and not item.cut_usable:
            return ObjectionSet((), {}, R_FIX_OPTION_MISSING)
        out.append(item)
        evidence[obj_id] = str(getattr(obj, "evidence", "") or "")
    if not out:
        return ObjectionSet((), {}, R_EMPTY_SET_UNEXPLAINED)
    if len({o.obj_id for o in out}) != len(out) or round_number < 1:
        return ObjectionSet((), {}, R_IDS_INVALID)
    return ObjectionSet(tuple(out), evidence)


def ledger_refusal(rendered: str | None) -> str | None:
    """``ledger_unreadable`` when the ledger could not be built, ``ledger_over_budget`` when it
    was replaced by the over-budget notice (v2 §2 B10), else ``None``."""
    if rendered is None:
        return R_LEDGER_UNREADABLE
    if OVER_BUDGET_MARK in rendered:
        return R_LEDGER_OVER_BUDGET
    return None


_FILE_RE = re.compile(r"^diff --git a/(.*?) b/(.*)$")


def split_hunks(interdiff: str) -> tuple[list[tuple[str, str]], list[str]]:
    """``([(ref, text)], hunkless)`` — every ``@@`` hunk as ``H1..Hn`` in order, each led by its
    file path, and every file section that has no hunk at all (v2 §3: such a file is
    ``delta_unreadable``). ``---`` / ``+++`` count as headers only before a section's first
    hunk, so a removed line that starts with ``--`` stays in its hunk. Pinned by
    tests/test_final_check_material.py::test_split_hunks_*."""
    hunks: list[tuple[str, str]] = []
    hunkless: list[str] = []
    path = "?"
    current: list[str] | None = None
    section_hunks = 0
    in_section = False

    def flush() -> None:
        if current is not None:
            hunks.append((f"H{len(hunks) + 1}", "\n".join(current)))

    def close_section() -> None:
        if in_section and section_hunks == 0:
            hunkless.append(path)

    for line in interdiff.splitlines():
        match = _FILE_RE.match(line)
        if match is not None:
            flush()
            close_section()
            current = None
            path = match.group(2)
            section_hunks = 0
            in_section = True
            continue
        if current is None and (line.startswith("--- ") or line.startswith("+++ ")):
            continue
        if line.startswith("@@"):
            flush()
            section_hunks += 1
            current = [f"file: {path}", line]
            continue
        if current is not None:
            current.append(line)
    flush()
    close_section()
    return hunks, hunkless


FINAL_CHECK_INSTRUCTIONS = """\
You are the PR gate's final check after the review-round cap. Do NOT review the PR afresh and do \
NOT raise new objections. For each open blocking objection below, decide only whether the delta \
(the change since the last review) fixes it exactly as its fix_min or its fix_cut proposed. For \
each hunk, say which objections it fixes, whether it adds behaviour beyond those fixes, and \
whether it weakens a test or a check. List a regression only if this delta introduced it.

Answer with ONE JSON object and nothing else:
{"items": [{"obj_id": "...", "status": "fixed_per_min|fixed_per_cut|not_fixed|unclear", \
"hunks": ["H1", ...]}],
 "hunks": [{"ref": "H1", "fixes": ["Obj-..."], "extra_behavior": "none|present|unknown", \
"weakens_verification": false, "lines": "short note"}],
 "regressions": [{"evidence": "what regressed and where"}]}
Every objection id and every hunk ref below must appear exactly once."""


def _objections_json(objections: Sequence[OpenObjection], evidence: dict[str, str]) -> str:
    objs = [
        {
            "obj_id": o.obj_id,
            "evidence": evidence.get(o.obj_id, ""),
            "fix_min": o.fix_min,
            "fix_cut": o.fix_cut,
        }
        for o in objections
    ]
    return json.dumps(objs, ensure_ascii=False, indent=1)


def _user_prompt(
    pr_slug: str, ledger: str, objections_json: str, hunks: Sequence[tuple[str, str]]
) -> str:
    parts = [
        f"PR: {pr_slug}",
        "## Ledger of earlier rounds (context only)",
        ledger,
        "## Open blocking objections",
        objections_json,
        "## Delta hunks",
    ]
    parts += [f"### {ref}\n{text}" for ref, text in hunks]
    return "\n\n".join(parts)


def _bytes(text: str) -> int:
    return len(text.encode("utf-8", "surrogateescape"))


def prompt_size_summary(
    *,
    pr_slug: str,
    ledger: str,
    objections: Sequence[OpenObjection],
    evidence: dict[str, str],
    hunks: Sequence[tuple[str, str]],
) -> str:
    """The prompt's parts in UTF-8 bytes, for the card's facts (v12/v13 §2(b)): instructions,
    ledger, objections, hunks (with their count), and the total :func:`build_prompt` compares with
    :data:`FINAL_CHECK_PROMPT_MAX_BYTES`. Only called once a prompt is built; a check that ends
    before that records no sizes (unmeasured, Einstein round 13 advisory 4). The total is pinned
    to build_prompt's own count by
    tests/test_final_check_material.py::test_prompt_size_summary_total_matches_budget_count."""
    objections_json = _objections_json(objections, evidence)
    user = _user_prompt(pr_slug, ledger, objections_json, hunks)
    total = _bytes(FINAL_CHECK_INSTRUCTIONS) + _bytes(user)
    hunk_bytes = sum(_bytes(f"### {ref}\n{text}") for ref, text in hunks)
    return (
        f"instructions={_bytes(FINAL_CHECK_INSTRUCTIONS)} ledger={_bytes(ledger)}"
        f" objections={_bytes(objections_json)} hunks={hunk_bytes} (n={len(hunks)})"
        f" total={total} max={FINAL_CHECK_PROMPT_MAX_BYTES}"
    )


def build_prompt(
    *,
    pr_slug: str,
    ledger: str,
    objections: Sequence[OpenObjection],
    evidence: dict[str, str],
    hunks: Sequence[tuple[str, str]],
) -> tuple[str, str] | str:
    """``(system, user)``, or :data:`~.final_check.R_PROMPT_OVER_BUDGET` when the two together
    exceed :data:`FINAL_CHECK_PROMPT_MAX_BYTES` (pinned by
    tests/test_final_check_material.py::test_prompt_over_budget_is_refused)."""
    user = _user_prompt(pr_slug, ledger, _objections_json(objections, evidence), hunks)
    size = _bytes(FINAL_CHECK_INSTRUCTIONS) + _bytes(user)  # the summary's own count
    if size > FINAL_CHECK_PROMPT_MAX_BYTES:
        return R_PROMPT_OVER_BUDGET
    return FINAL_CHECK_INSTRUCTIONS, user


__all__ = [
    "FINAL_CHECK_INSTRUCTIONS",
    "FINAL_CHECK_PROMPT_MAX_BYTES",
    "ObjectionSet",
    "build_prompt",
    "ledger_refusal",
    "open_objection_set",
    "prompt_size_summary",
    "split_hunks",
]
