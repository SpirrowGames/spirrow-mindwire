"""The decision material's human stop (:mod:`spirrow_mindwire.conductor.human_stop`).

magickit "判例による一次対応" §C. The writer-to-reader round trips (the real R6 note and the real
guard (i) relay read back) live in ``tests/test_conductor_core.py``
(``test_the_r6_note_written_is_the_human_stop_read`` /
``test_the_guard_i_relay_written_is_the_human_stop_read``); this file pins the reader's edges.
"""

from __future__ import annotations

import pytest

from spirrow_mindwire.conductor.core import CONDUCTOR_RELAY_AUTHOR, GUARD_I_REDIRECT_TITLE
from spirrow_mindwire.conductor.gate_records import (
    ADVISORY_PROMOTED_MERGE,
    ADVISORY_PROMOTED_MERGE_WAIT,
    MERGE_WAIT_LINE,
    RELAY_AUTHOR,
    admission_line,
    has_advisory_promoted_marker,
    render_admission_heading,
    render_admission_line,
    render_advisory_promoted_marker,
)
from spirrow_mindwire.conductor.human_stop import HumanStop, classify_human_stop
from spirrow_mindwire.gate_admission import GateAdmission

REF = "acme/widgets#7"
HEAD = "0123456789abcdef0123456789abcdef01234567"

#: Every rule the gate admission decides with (``gate_admission.py``); D3 crosses them with every
#: ``GateAdmission`` value.
_RULES = (
    "R0-OVERRIDE", "R1a", "R1b", "R1c", "R1d", "R1e", "R1f", "R2", "R3", "R4", "R5", "R6", "R7",
)  # fmt: skip


def _admission_post(admission: GateAdmission, rule: str, ref: str = REF) -> str:
    return (
        f"{render_admission_heading(ref)}\n\n"
        f"{render_admission_line(admission, rule)}\n\n"
        "reason\n\nNEXT: human"
    )


def _guard_i_relay(target: str = "human") -> str:
    return f"{GUARD_I_REDIRECT_TITLE} (design→implement Tier-C gate)\n\nbody\n\nNEXT: {target}"


# --- admission_line ---------------------------------------------------------------------------


def test_render_admission_line_is_the_line_the_posts_carried() -> None:
    # The five writers in conductor.core used to spell this f-string inline; the helper must
    # keep the text byte-identical (1b and humans read these posts).
    assert (
        render_admission_line(GateAdmission.ALREADY_REVIEWED, "R6")
        == "ADMISSION: already_reviewed (rule=R6)"
    )
    assert (
        render_admission_line(GateAdmission.ROUTE_IMPLEMENTER, "R4")
        == "ADMISSION: route_implementer (rule=R4)"
    )


@pytest.mark.parametrize("rule", _RULES)
@pytest.mark.parametrize("admission", list(GateAdmission))
def test_render_admission_line_matches_the_replaced_f_string_byte_for_byte(
    admission: GateAdmission, rule: str
) -> None:
    # v0.3 D3: the five sites in conductor.core wrote
    # ``f"ADMISSION: {decision.admission.value} (rule={decision.rule})\n\n"`` inline, with the
    # heading line and a blank line before it. Rebuild both with the same surrounding concatenation
    # and compare whole strings, not substrings.
    heading = render_admission_heading(REF)
    before = f"{heading}\n\nADMISSION: {admission.value} (rule={rule})\n\nreason\n\n"
    after = f"{heading}\n\n{render_admission_line(admission, rule)}\n\nreason\n\n"
    assert after == before
    # And the reader reads the writer back (the round trip).
    assert admission_line(after) == (admission.value, rule)


@pytest.mark.parametrize("admission", list(GateAdmission))
def test_admission_line_reads_every_value_back(admission: GateAdmission) -> None:
    assert admission_line(_admission_post(admission, "R9")) == (admission.value, "R9")


def test_admission_line_needs_the_heading_on_the_first_line() -> None:
    body = "quoting it:\n\n" + _admission_post(GateAdmission.ALREADY_REVIEWED, "R6")
    assert admission_line(body) is None


def test_admission_line_must_be_directly_under_the_heading() -> None:
    body = (
        f"{render_admission_heading(REF)}\n\nsomething else\n\n"
        f"{render_admission_line(GateAdmission.ALREADY_REVIEWED, 'R6')}"
    )
    assert admission_line(body) is None


def test_admission_line_rejects_a_malformed_line() -> None:
    for line in (
        "ADMISSION: already_reviewed",
        "ADMISSION: already_reviewed (rule=R6) trailing",
        "ADMISSION: Already_Reviewed (rule=R6)",
    ):
        assert admission_line(f"{render_admission_heading(REF)}\n\n{line}\n") is None


# --- classify_human_stop -----------------------------------------------------------------------


def test_r6_note_is_already_reviewed_with_its_pr_ref() -> None:
    body = _admission_post(GateAdmission.ALREADY_REVIEWED, "R6")
    result = classify_human_stop(RELAY_AUTHOR, body)
    assert result.kind is HumanStop.ALREADY_REVIEWED
    assert result.pr_ref == REF


@pytest.mark.parametrize(
    "admission", [a for a in GateAdmission if a is not GateAdmission.ALREADY_REVIEWED]
)
def test_other_admission_posts_have_no_kind(admission: GateAdmission) -> None:
    result = classify_human_stop(RELAY_AUTHOR, _admission_post(admission, "R3"))
    assert result.kind is None and result.pr_ref is None


def test_an_r6_note_by_another_author_has_no_kind() -> None:
    body = _admission_post(GateAdmission.ALREADY_REVIEWED, "R6")
    for author in ("Bohr", "human", CONDUCTOR_RELAY_AUTHOR, ""):
        assert classify_human_stop(author, body).kind is None


def test_guard_i_relay_is_guard_i_redirect() -> None:
    result = classify_human_stop(CONDUCTOR_RELAY_AUTHOR, _guard_i_relay("human"))
    assert result.kind is HumanStop.GUARD_I_REDIRECT
    assert result.pr_ref is None


def test_guard_i_relay_back_to_its_author_has_no_kind() -> None:
    # v0.3 D2 (ii): a relay addressed to its author does not stop on the human.
    for target in ("Bohr", "Heisenberg"):
        result = classify_human_stop(CONDUCTOR_RELAY_AUTHOR, _guard_i_relay(target))
        assert result.kind is None and result.pr_ref is None


# --- v0.3 D2: an R6 post that is not a human stop -------------------------------------------------


def _r6(tail: str) -> str:
    return (
        f"{render_admission_heading(REF)}\n\n"
        f"{render_admission_line(GateAdmission.ALREADY_REVIEWED, 'R6')}\n\nreason\n\n{tail}"
    )


@pytest.mark.parametrize("route", [ADVISORY_PROMOTED_MERGE, ADVISORY_PROMOTED_MERGE_WAIT])
def test_a_promotion_note_has_no_kind(route: str) -> None:
    marker = render_advisory_promoted_marker(head=HEAD, route=route)
    tails = {
        ADVISORY_PROMOTED_MERGE_WAIT: f"{MERGE_WAIT_LINE}\nNEXT: human\n\n{marker}",
        # Even ending NEXT: human, a promotion marker keeps it out (D2 (iii)).
        ADVISORY_PROMOTED_MERGE: f"NEXT: human\n\n{marker}",
    }
    result = classify_human_stop(RELAY_AUTHOR, _r6(tails[route]))
    assert result.kind is None and result.pr_ref is None


def test_a_merge_wait_r6_note_has_no_kind() -> None:
    result = classify_human_stop(RELAY_AUTHOR, _r6(f"{MERGE_WAIT_LINE}\nNEXT: human"))
    assert result.kind is None and result.pr_ref is None


def test_a_markerless_merge_self_r6_post_has_no_kind() -> None:
    # Obj-1-1: no promotion marker and no MERGE-WAIT line, but it hands to the implementer.
    body = _r6(f"MERGE-SELF: merge {REF}\nNEXT: Heisenberg")
    assert not has_advisory_promoted_marker(body)
    result = classify_human_stop(RELAY_AUTHOR, body)
    assert result.kind is None and result.pr_ref is None


def test_an_r6_note_with_no_next_line_has_no_kind() -> None:
    result = classify_human_stop(RELAY_AUTHOR, _r6("no handoff"))
    assert result.kind is None


def test_the_marker_reader_is_head_agnostic() -> None:
    for head in (HEAD, "fedcba9876543210fedcba9876543210fedcba98"):
        marker = render_advisory_promoted_marker(head=head, route=ADVISORY_PROMOTED_MERGE)
        assert has_advisory_promoted_marker(f"x\n{marker}")
    assert not has_advisory_promoted_marker("<!-- mindwire:advisory-promoted v1 -->")


def test_guard_i_title_by_another_author_or_not_first_has_no_kind() -> None:
    assert classify_human_stop("Bohr", _guard_i_relay()).kind is None
    assert classify_human_stop(RELAY_AUTHOR, _guard_i_relay()).kind is None
    quoted = "see below\n\n" + _guard_i_relay()
    assert classify_human_stop(CONDUCTOR_RELAY_AUTHOR, quoted).kind is None


def test_plain_heads_have_no_kind() -> None:
    for author, body in (
        ("Bohr", "please decide\n\nNEXT: human"),
        (CONDUCTOR_RELAY_AUTHOR, "Conductor stop — round cap\n\nNEXT: human"),
        (RELAY_AUTHOR, ""),
        ("", ""),
    ):
        result = classify_human_stop(author, body)
        assert result.kind is None and result.pr_ref is None
