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
    RELAY_AUTHOR,
    admission_line,
    render_admission_heading,
    render_admission_line,
)
from spirrow_mindwire.conductor.human_stop import HumanStop, classify_human_stop
from spirrow_mindwire.gate_admission import GateAdmission

REF = "acme/widgets#7"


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
    for target in ("human", "Bohr"):
        result = classify_human_stop(CONDUCTOR_RELAY_AUTHOR, _guard_i_relay(target))
        assert result.kind is HumanStop.GUARD_I_REDIRECT
        assert result.pr_ref is None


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
