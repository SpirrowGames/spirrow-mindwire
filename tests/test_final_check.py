"""Pure parts of the post-cap final check (thread T-pr-gate-cap-final-closure-check, v2..v10)."""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import pytest

from spirrow_mindwire.naysayer import final_check as fc
from spirrow_mindwire.naysayer.final_check_material import FINAL_CHECK_INSTRUCTIONS

GATE = "spirrowgames-ops"
H1 = "a" * 40
H2 = "b" * 40
C1 = "1" * 32
C2 = "2" * 32
PR = "o/r#7"


@dataclass(frozen=True)
class Rev:
    login: str
    state: str
    body: str
    review_id: str | None = None
    commit_id: str | None = None


def _body(marker: str, event: str = "COMMENT", head: str = H1, text: str = "card") -> str:
    footer = f"<!-- mindwire:verdict head_sha={head} event={event} -->"
    return f"{text}\n\nVERDICT: {event}\n{marker}\n\n{footer}\n\nADR-INDEX: unavailable"


def _marker(
    claim: str = C1, outcome: str = "human", head: str = H1, reasons: Sequence[str] = ("not_fixed",)
) -> str:
    return fc.render_marker(claim_id=claim, outcome=outcome, reasons=reasons, head_sha=head)


def _approve_rev(
    claim: str = C1, state: str = "APPROVED", rid: str = "10", commit: str = H1, login: str = GATE
) -> Rev:
    body = _body(_marker(claim, "approve", commit, ()), "APPROVE", commit)
    return Rev(login, state, body, rid, commit)


def _human_rev(claim: str = C1, rid: str = "11", commit: str = H1, login: str = GATE) -> Rev:
    return Rev(login, "COMMENTED", _body(_marker(claim, "human", commit)), rid, commit)


def _legacy_rev(login: str = GATE) -> Rev:
    body = (
        "Naysayer review-round cap reached for o/r#7 (6 prior verdict reviews >= cap 6). "
        "Escalating to the human (Tier-C) instead of spending another review — x"
        f"\n\nVERDICT: COMMENT\n\n<!-- mindwire:verdict head_sha={H1} event=COMMENT -->"
        "\n\nADR-INDEX: unavailable"
    )
    return Rev(login, "COMMENTED", body, "9", H1)


# --- markers ---------------------------------------------------------------------------------


def test_render_marker_round_trips() -> None:
    markers = fc.trusted_fc_markers([_human_rev()], gate_login=GATE)
    assert [(m.kind, m.state, m.claim_id, m.reasons) for m in markers] == [
        (fc.FcKind.HUMAN, fc.FcState.COMMENTED, C1, ("not_fixed",))
    ]
    with pytest.raises(ValueError):
        fc.render_marker(claim_id="XYZ", outcome="human", reasons=(), head_sha=H1)


def test_trusted_markers_reject_other_login() -> None:
    assert fc.trusted_fc_markers([_human_rev(login="someone")], gate_login=GATE) == []
    assert fc.trusted_fc_markers([_legacy_rev(login="someone")], gate_login=GATE) == []


def test_trusted_markers_reject_marker_not_last_before_footer() -> None:
    footer = f"<!-- mindwire:verdict head_sha={H1} event=COMMENT -->"
    quoted = f"> {_marker()}\n\nVERDICT: COMMENT\n\n{footer}"
    early = f"{_marker()}\nmore text\n\n{footer}"
    fenced = f"```\n{_marker()}\n\n{footer}"
    for body in (quoted, early, fenced):
        assert fc.trusted_fc_markers([Rev(GATE, "COMMENTED", body)], gate_login=GATE) == []


def test_trusted_markers_reject_two_footers() -> None:
    body = _human_rev().body + f"\n<!-- mindwire:verdict head_sha={H1} event=COMMENT -->"
    assert fc.trusted_fc_markers([Rev(GATE, "COMMENTED", body)], gate_login=GATE) == []


def test_trusted_markers_pair_outcome_and_state() -> None:
    approve_body = _approve_rev().body
    human_body = _human_rev().body
    bad = [
        Rev(GATE, "COMMENTED", approve_body),
        Rev(GATE, "APPROVED", human_body),
        Rev(GATE, "DISMISSED", human_body),
        Rev(GATE, "CHANGES_REQUESTED", approve_body),
    ]
    assert fc.trusted_fc_markers(bad, gate_login=GATE) == []
    good = fc.trusted_fc_markers(
        [_approve_rev(), _approve_rev(state="DISMISSED", rid="12")], gate_login=GATE
    )
    assert [m.state for m in good] == [fc.FcState.APPROVED, fc.FcState.DISMISSED]


def test_trusted_markers_read_legacy_escalation() -> None:
    (m,) = fc.trusted_fc_markers([_legacy_rev()], gate_login=GATE)
    assert m.kind is fc.FcKind.LEGACY and m.claim_id is None


# --- sidecar ---------------------------------------------------------------------------------


def _lines(*records: dict[str, Any]) -> bytes:
    return b"".join(fc.sidecar_line(r) for r in records)


def test_sidecar_round_trip_and_human_wins() -> None:
    data = _lines(
        fc.claim_record(claim_id=C1, pr=PR, head_sha=H1),
        fc.result_record(claim_id=C1, outcome="approve", reasons=(), card={}),
        fc.override_record(claim_id=C1, reason="head_moved", card={"k": 1}),
    )
    state = fc.parse_sidecar(data)
    rec = state.claims[C1]
    assert rec.result == "approve" and rec.human_decided
    assert rec.human_reasons() == ("head_moved",) and rec.human_card() == {"k": 1}


def test_sidecar_torn_tail_is_corrupt() -> None:
    data = _lines(fc.claim_record(claim_id=C1, pr=PR, head_sha=H1))
    with pytest.raises(fc.SidecarCorruptError):
        fc.parse_sidecar(data[:-5])


@pytest.mark.parametrize(
    "records",
    [
        [fc.result_record(claim_id=C1, outcome="approve", reasons=(), card={})],
        [
            fc.claim_record(claim_id=C1, pr=PR, head_sha=H1),
            fc.claim_record(claim_id=C1, pr=PR, head_sha=H1),
        ],
        [
            fc.claim_record(claim_id=C1, pr=PR, head_sha=H1),
            fc.result_record(claim_id=C1, outcome="approve", reasons=(), card={}),
            fc.result_record(claim_id=C1, outcome="human", reasons=(), card={}),
        ],
        [{"v": 1, "kind": "other", "claim_id": C1}],
    ],
)
def test_sidecar_rejects_bad_sequences(records: list[dict[str, Any]]) -> None:
    with pytest.raises(fc.SidecarCorruptError):
        fc.parse_sidecar(_lines(*records))


# --- state table -----------------------------------------------------------------------------


def _state(
    records: Sequence[dict[str, Any]] = (),
    reviews: Sequence[Rev] = (),
    head: str = H1,
    latest: str | None = None,
    ci: bool = True,
) -> fc.Decision:
    return fc.decide_state(
        pr=PR,
        head_sha=head,
        sidecar=fc.parse_sidecar(_lines(*records)),
        markers=fc.trusted_fc_markers(list(reviews), gate_login=GATE),
        latest_verdict_review_id_on_head=latest,
        ci_success=ci,
    )


CLAIM = fc.claim_record(claim_id=C1, pr=PR, head_sha=H1)
APPROVED = fc.result_record(claim_id=C1, outcome="approve", reasons=(), card={})
HUMAN = fc.result_record(claim_id=C1, outcome="human", reasons=("not_fixed",), card={"c": 1})


def test_state_entry_without_claim() -> None:
    assert _state().action is fc.Action.ENTRY


def test_state_revisit_when_human_delivered() -> None:
    d = _state([CLAIM, HUMAN], [_human_rev()])
    assert d.action is fc.Action.REVISIT_HUMAN


def test_state_repost_when_human_decided_but_not_delivered() -> None:
    d = _state([CLAIM, HUMAN])
    assert d.action is fc.Action.REPOST_HUMAN
    assert d.reasons == ("not_fixed",) and d.card == {"c": 1}


def test_state_other_submitted_review_on_head_is_not_delivery() -> None:
    # An L1 COMMENT / the final APPROVE on the same head carries no human marker for the claim.
    plain = Rev(GATE, "COMMENTED", "CI pending\n\nVERDICT: COMMENT", "5", H1)
    override = fc.override_record(claim_id=C1, reason="ci_changed", card={})
    d = _state([CLAIM, APPROVED, override], [plain, _approve_rev()])
    assert d.action is fc.Action.REPOST_HUMAN and d.reasons == ("ci_changed",)


def test_state_legacy_escalation_is_terminal_without_sidecar() -> None:
    assert _state((), [_legacy_rev()]).action is fc.Action.REVISIT_HUMAN


def test_state_restore_approval() -> None:
    d = _state([CLAIM, APPROVED], [_approve_rev()], latest="10")
    assert d.action is fc.Action.RESTORE_APPROVAL


def test_state_restore_needs_ci_and_latest_verdict() -> None:
    assert _state([CLAIM, APPROVED], [_approve_rev()], latest="10", ci=False).reasons == (
        "ci_changed",
    )
    assert _state([CLAIM, APPROVED], [_approve_rev()], latest="99").reasons == (
        "final_check_spent",
    )
    assert _state([CLAIM, APPROVED], [_approve_rev()], head=H2).reasons == ("head_moved",)


def test_state_override_rows() -> None:
    assert _state([CLAIM]).reasons == ("final_check_interrupted",)
    assert _state([CLAIM, APPROVED]).reasons == ("approve_undelivered",)
    d = _state([CLAIM, APPROVED], [_approve_rev(state="DISMISSED")], latest="10")
    assert d.action is fc.Action.OVERRIDE_HUMAN and d.reasons == ("final_check_spent",)


def test_state_dismissed_approval_without_sidecar_still_claims() -> None:
    d = _state((), [_approve_rev(state="DISMISSED")])
    assert d.action is fc.Action.OVERRIDE_HUMAN and d.claim_id == C1
    assert d.recover_head == H1 and _state([CLAIM]).recover_head is None


def test_state_approval_without_sidecar_is_not_restored() -> None:
    d = _state((), [_approve_rev()], latest="10")
    assert d.action is fc.Action.OVERRIDE_HUMAN


def test_state_forged_markers_do_not_claim() -> None:
    assert _state((), [_approve_rev(login="x"), _human_rev(login="x")]).action is fc.Action.ENTRY


def test_state_human_after_approval_wins_over_return_to_h1() -> None:
    override = fc.override_record(claim_id=C1, reason="head_moved", card={})
    reviews = [_approve_rev(), _human_rev(rid="12", commit=H2)]
    assert _state([CLAIM, APPROVED, override], reviews, latest="10").action is (
        fc.Action.REVISIT_HUMAN
    )


# --- model answer ----------------------------------------------------------------------------

OBJ_A = fc.OpenObjection("Obj-6-1", "do x", "none: no cut")
OBJ_B = fc.OpenObjection("Obj-6-2", "", "drop y")


def _answer(
    items: list[dict[str, Any]] | None = None,
    hunks: list[dict[str, Any]] | None = None,
    regressions: Sequence[dict[str, Any]] = (),
) -> str:
    if items is None:
        items = [{"obj_id": f"Obj-6-{n}", "status": s, "hunks": [f"H{n}"]}
                 for n, s in ((1, "fixed_per_min"), (2, "fixed_per_cut"))]  # fmt: skip
    if hunks is None:
        hunks = [{"ref": f"H{n}", "fixes": [f"Obj-6-{n}"], "extra_behavior": "none",
                  "weakens_verification": False} for n in (1, 2)]  # fmt: skip
    return json.dumps({"items": items, "hunks": hunks, "regressions": list(regressions)})


def _judge(text: str) -> fc.Judgement:
    return fc.judge_output(text, objections=[OBJ_A, OBJ_B], hunk_refs=["H1", "H2"])


def test_judge_approves_full_answer() -> None:
    assert _judge(_answer()).outcome == "approve"
    assert _judge("```json\n" + _answer() + "\n```").outcome == "approve"


def test_judge_unparsed() -> None:
    assert _judge("not json").reasons == ("final_check_unparsed",)


def test_judge_partial_answer_is_incomplete() -> None:
    items = [{"obj_id": "Obj-6-1", "status": "fixed_per_min", "hunks": ["H1"]}]
    hunks = [
        {"ref": "H1", "fixes": ["Obj-6-1"], "extra_behavior": "none", "weakens_verification": False}
    ]
    assert _judge(_answer(items=items, hunks=hunks)).reasons == ("output_incomplete",)


def test_judge_fix_option_must_exist() -> None:
    items = [
        {"obj_id": "Obj-6-1", "status": "fixed_per_cut", "hunks": ["H1"]},  # cut is none:
        {"obj_id": "Obj-6-2", "status": "fixed_per_cut", "hunks": ["H2"]},
    ]
    assert _judge(_answer(items=items)).reasons == ("output_incomplete",)
    items = [
        {"obj_id": "Obj-6-1", "status": "fixed_per_min", "hunks": ["H1"]},
        {"obj_id": "Obj-6-2", "status": "fixed_per_min", "hunks": ["H2"]},  # no fix_min
    ]
    assert _judge(_answer(items=items)).reasons == ("output_incomplete",)


def test_judge_relation_must_match_both_ways() -> None:
    items = [
        {"obj_id": "Obj-6-1", "status": "fixed_per_min", "hunks": ["H1", "H2"]},
        {"obj_id": "Obj-6-2", "status": "fixed_per_cut", "hunks": ["H2"]},
    ]
    assert _judge(_answer(items=items)).reasons == ("output_incomplete",)


def test_judge_rejection_reasons() -> None:
    items = [
        {"obj_id": "Obj-6-1", "status": "not_fixed", "hunks": []},
        {"obj_id": "Obj-6-2", "status": "unclear", "hunks": []},
    ]
    hunks = [
        {"ref": "H1", "fixes": [], "extra_behavior": "present", "weakens_verification": True},
        {"ref": "H2", "fixes": [], "extra_behavior": "none", "weakens_verification": False},
    ]
    j = _judge(_answer(items=items, hunks=hunks, regressions=[{"hunk_ref": "H1", "evidence": "e"}]))
    assert j.outcome == "human"
    assert j.reasons == (
        "not_fixed",
        "unclear",
        "beyond_fix",
        "weakens_verification",
        "regression_in_delta",
    )


def test_judge_mixed_hunk_goes_to_human() -> None:
    hunks = [
        {
            "ref": "H1",
            "fixes": ["Obj-6-1"],
            "extra_behavior": "present",
            "weakens_verification": False,
        },
        {
            "ref": "H2",
            "fixes": ["Obj-6-2"],
            "extra_behavior": "none",
            "weakens_verification": False,
        },
    ]
    assert _judge(_answer(hunks=hunks)).reasons == ("beyond_fix",)


# --- tally -----------------------------------------------------------------------------------


def test_tally_counts_once_per_claim_and_skips_legacy() -> None:
    sidecar = fc.parse_sidecar(_lines(CLAIM, HUMAN))
    markers = fc.trusted_fc_markers(
        [_human_rev(), _human_rev(rid="13"), _legacy_rev()], gate_login=GATE
    )
    t = fc.tally(sidecar=sidecar, markers_by_pr={("o/r", 7): markers}, pr_key={PR: ("o/r", 7)})
    assert t == fc.Tally(started=1, approved=0, human_decided=1, human_delivered=1)


def test_tally_decided_but_undelivered_and_dismissed() -> None:
    sidecar = fc.parse_sidecar(_lines(CLAIM, HUMAN))
    t = fc.tally(sidecar=sidecar, markers_by_pr={}, pr_key={PR: ("o/r", 7)})
    assert t == fc.Tally(1, 0, 1, 0)
    markers = fc.trusted_fc_markers(
        [_approve_rev(), _approve_rev(state="DISMISSED", rid="12")], gate_login=GATE
    )
    t = fc.tally(sidecar=fc.parse_sidecar(b""), markers_by_pr={("o/r", 7): markers}, pr_key={})
    assert t == fc.Tally(1, 1, 0, 0)


def test_tally_ignores_forged_markers() -> None:
    markers = fc.trusted_fc_markers(
        [_human_rev(login="x"), _approve_rev(login="x")], gate_login=GATE
    )
    t = fc.tally(sidecar=fc.parse_sidecar(b""), markers_by_pr={("o/r", 7): markers}, pr_key={})
    assert t == fc.Tally(0, 0, 0, 0)


# --- Delta L→H (v6 §5, v5 §5) ------------------------------------------------------------------

M = "c" * 40


def _facts(**over: Any) -> fc.DeltaFacts:
    base: dict[str, Any] = {
        "prev_merge_base": M,
        "now_merge_base": M,
        "prev_is_ancestor": True,
        "lists_complete": True,
        "range_files": frozenset({"a.py"}),
        "special_changes": (),
    }
    base.update(over)
    return fc.DeltaFacts(**base)


def test_delta_same_base_complete_is_judgeable() -> None:
    assert fc.check_delta(_facts(), interdiff_text="diff", examined=frozenset({"a.py"})) is None


@pytest.mark.parametrize(
    ("over", "reason"),
    [
        ({"now_merge_base": "d" * 40}, fc.R_BASE_MOVED),
        ({"prev_merge_base": None}, fc.R_BASE_MOVED),
        ({"now_merge_base": None}, fc.R_BASE_MOVED),
        ({"prev_is_ancestor": False}, fc.R_DELTA_UNREADABLE),
        ({"prev_is_ancestor": None}, fc.R_DELTA_UNREADABLE),
        ({"lists_complete": False}, fc.R_DELTA_UNREADABLE),
        ({"range_files": frozenset({"a.py", "b.py"})}, fc.R_DELTA_UNREADABLE),
        ({"special_changes": ("bin.dat",)}, fc.R_DELTA_UNREADABLE),
        ({"range_files": frozenset()}, fc.R_DELTA_UNREADABLE),
    ],
)
def test_delta_refusals(over: dict[str, Any], reason: str) -> None:
    got = fc.check_delta(_facts(**over), interdiff_text="diff", examined=frozenset({"a.py"}))
    assert got is not None and got[0] == reason


def test_delta_base_moved_without_ancestry_is_base_moved() -> None:
    # Einstein round 5 B3 / v13 §1: a moved base reaches the automatic judgement only when the
    # old merge-base is shown to be an ancestor of the new one, however the files line up.
    for advanced in (None, False):
        got = fc.check_delta(
            _facts(now_merge_base="d" * 40, base_advanced=advanced),
            interdiff_text="diff",
            examined=frozenset({"a.py"}),
        )
        assert got is not None and got[0] == fc.R_BASE_MOVED


def test_delta_advanced_base_with_built_interdiff_is_judgeable() -> None:
    # v13 §1: L...H also holds the base's own changes (b.py), which the same-base-only
    # ``L...H ⊆ examined`` check would refuse.
    facts = _facts(
        now_merge_base="d" * 40, base_advanced=True, range_files=frozenset({"a.py", "b.py"})
    )
    assert fc.check_delta(facts, interdiff_text="diff", examined=frozenset({"a.py"})) is None


def test_delta_advanced_base_conflict_names_the_builder_reason() -> None:
    facts = _facts(now_merge_base="d" * 40, base_advanced=True)
    got = fc.check_delta(
        facts,
        interdiff_text=None,
        examined=frozenset(),
        interdiff_reason="patch-does-not-apply (a.py)",
    )
    assert got == (fc.R_DELTA_UNREADABLE, "interdiff not built: patch-does-not-apply (a.py)")


def test_delta_advanced_base_still_needs_complete_lists_and_no_binary() -> None:
    for over in ({"lists_complete": False}, {"special_changes": ("m.uasset",)}):
        facts = _facts(now_merge_base="d" * 40, base_advanced=True, **over)
        got = fc.check_delta(facts, interdiff_text="diff", examined=frozenset({"a.py"}))
        assert got is not None and got[0] == fc.R_DELTA_UNREADABLE


def test_delta_unbuilt_interdiff_refused() -> None:
    got = fc.check_delta(_facts(), interdiff_text=None, examined=frozenset())
    assert got is not None and got[0] == fc.R_DELTA_UNREADABLE


@pytest.mark.anyio
async def test_interdiff_same_base_keeps_in_file_changes() -> None:
    # v6 §5: with one merge-base, the interdiff is L vs H per file — an in-file change is kept
    # and ``examined`` is the union of both PR diffs' paths.
    from spirrow_mindwire.naysayer.interdiff import build_interdiff

    files = {
        ("a.py", M): "x = 1\ndefault = False\n",
        ("a.py", H1): "x = 2\ndefault = False\n",
        ("a.py", H2): "x = 2\ndefault = True\n",
        ("b.py", M): None,
        ("b.py", H1): None,
        ("b.py", H2): "new\n",
    }

    async def read_at(path: str, ref: str) -> str | None:
        return files[(path, ref)]

    got = await build_interdiff(
        read_at,
        prev_base=M,
        prev_head=H1,
        now_base=M,
        now_head=H2,
        prev_paths=["a.py"],
        now_paths=["a.py", "b.py"],
    )
    assert got.examined == frozenset({"a.py", "b.py"})
    assert got.text is not None
    assert "-default = False" in got.text and "+default = True" in got.text
    assert "-x = 1" not in got.text
    assert "+new" in got.text


# --- round 1 PR-gate findings ------------------------------------------------------------------


def test_state_restore_needs_claim_and_marker_head_to_agree() -> None:
    moved_claim = fc.claim_record(claim_id=C1, pr=PR, head_sha=H2)
    assert _state([moved_claim, APPROVED], [_approve_rev()], latest="10").reasons == ("head_moved",)
    marker_h2 = Rev(GATE, "APPROVED", _body(_marker(C1, "approve", H2, ()), "APPROVE"), "10", H1)
    assert _state([CLAIM, APPROVED], [marker_h2], latest="10").reasons == ("head_moved",)


@pytest.mark.parametrize(
    "above",
    [
        "````\n```\n",  # a shorter run does not close a four-backtick fence
        "```\n``` not a closer\n",  # text after the run does not close it
        "~~~~\n~~~\n",
        "```\n        ```\n",  # indented 4+ beyond the opener: content, not a closer
        "   ```\n    ```\n",  # a top-level closer is indented at most 3, whatever the opener
        "    ```\n",  # indented 4+ with no fence open: ambiguous, rejected
        "> ```\n",  # a fence inside a blockquote: ambiguous, rejected
        "- ```\n",  # a fence inside a list item: ambiguous, rejected
        "- item\n  ```\n```\n",  # a fence after a list item: ambiguous, rejected
        "```\n> ```\n",  # inside a fence, a prefixed run is content, not a closer
        "```\n- ```\n",
        "```\n1. ```\n",
        "```\n```\u00a0\n",  # only spaces/tabs may follow a closer
        "```\n```\u2028\n",  # U+2028 is not a Markdown line ending
    ],
)
def test_trusted_markers_reject_fenced_marker(above: str) -> None:
    body = _body(_marker(), text=above.rstrip("\n"))
    assert fc.trusted_fc_markers([Rev(GATE, "COMMENTED", body, "11", H1)], gate_login=GATE) == []


def test_trusted_markers_read_after_closed_long_fence() -> None:
    body = _body(_marker(), text="````\nx\n`````")
    assert (
        len(fc.trusted_fc_markers([Rev(GATE, "COMMENTED", body, "11", H1)], gate_login=GATE)) == 1
    )


@pytest.mark.parametrize(
    "item_over, hunk_over",
    [
        ({"obj_id": []}, {}),
        ({}, {"ref": {}}),
        ({"hunks": ["H1", "H1"]}, {}),
        ({}, {"fixes": ["Obj-6-1"] * 2}),
    ],
)
def test_judge_malformed_or_duplicate_ids_are_incomplete(
    item_over: dict[str, Any], hunk_over: dict[str, Any]
) -> None:
    items = [{"obj_id": "Obj-6-1", "status": "fixed_per_min", "hunks": ["H1"]} | item_over]
    hunks = [{"ref": "H1", "fixes": ["Obj-6-1"], "extra_behavior": "none",
              "weakens_verification": False} | hunk_over]  # fmt: skip
    j = fc.judge_output(_answer(items, hunks), objections=[OBJ_A], hunk_refs=["H1"])
    assert j.reasons == ("output_incomplete",)


def test_judge_duplicate_json_key_does_not_approve() -> None:
    text = _answer().replace(
        '"weakens_verification": false',
        '"weakens_verification": true, "weakens_verification": false',
        1,
    )
    assert _judge(text).reasons == ("final_check_unparsed",)


def test_judge_prompt_schema_regression_reaches_the_card() -> None:
    assert '"regressions": [{"evidence":' in FINAL_CHECK_INSTRUCTIONS
    j = _judge(_answer(regressions=[{"evidence": "new branch skips validation"}]))
    assert j.reasons == ("regression_in_delta",)
    assert j.regressions == ("new branch skips validation",)
