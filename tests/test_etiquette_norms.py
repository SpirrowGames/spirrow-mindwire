"""The composer-v4 prompt rules that carry the question etiquette stay pinned.

Thread T-decision-composer-prompt-v4-question-etiquette, rev.2/rev.3 §4 (msg-12836,
msg-12838). Prompt side only: the source document is in spirrow-docs and is not read in
CI (rev.2 §4); the source-side columns stay empty and marked until someone fills them in
from the document.
"""

from __future__ import annotations

import pytest

from spirrow_mindwire.decision_request.claude_code import _SYSTEM_PROMPT_V4
from spirrow_mindwire.decision_request.etiquette_norms import (
    ETIQUETTE_NORMS,
    SOURCE_UNVERIFIED,
    EtiquetteNorm,
    prompt_rule_sha256,
    prompt_rule_text,
)


@pytest.mark.parametrize("norm", ETIQUETTE_NORMS, ids=lambda n: f"rule-{n.prompt_rule}")
def test_prompt_rule_shas_match_the_table(norm: EtiquetteNorm) -> None:
    assert prompt_rule_sha256(_SYSTEM_PROMPT_V4, norm.prompt_rule) == norm.prompt_rule_sha256, (
        f"v4 prompt rule {norm.prompt_rule} changed: update its ETIQUETTE_NORMS row and say in "
        "the PR which etiquette rule the new wording carries"
    )


def test_table_covers_the_three_etiquette_rules() -> None:
    assert sorted(n.prompt_rule for n in ETIQUETTE_NORMS) == [5, 11, 12]


def test_source_side_is_explicit_about_its_evidence() -> None:
    # A row is either visibly unverified (no section sha) or carries the sha that was
    # checked against the document. Prompt-sha stability alone proves nothing about the
    # document (PR #720 gate round 1, Obj-1-14), so the table must say which it is.
    for norm in ETIQUETTE_NORMS:
        assert norm.source_section_basis
        if norm.source_status == SOURCE_UNVERIFIED:
            assert norm.source_section_sha256 is None
        else:
            assert norm.source_section is not None
            sha = norm.source_section_sha256
            assert sha is not None and len(sha) == 64
            assert all(c in "0123456789abcdef" for c in sha)


def test_rule_text_is_bounded_by_the_next_rule_and_output_shape() -> None:
    five = prompt_rule_text(_SYSTEM_PROMPT_V4, 5)
    assert five.startswith("5. In shape H a recommendation is REQUIRED.")
    assert "6. Declare" not in five
    twelve = prompt_rule_text(_SYSTEM_PROMPT_V4, 12)
    assert twelve.endswith("gain and loss speak about the same effect.")
    assert "OUTPUT SHAPE" not in twelve


def test_sha_ignores_trailing_whitespace_but_not_wording() -> None:
    base = "Hard rules:\n\n1. Alpha beta.\n\n2. Gamma.\n\nOUTPUT SHAPE\n"
    spaced = base.replace("Alpha beta.", "Alpha beta.   ")
    reworded = base.replace("Alpha beta.", "Alpha delta.")
    assert prompt_rule_sha256(spaced, 1) == prompt_rule_sha256(base, 1)
    assert prompt_rule_sha256(reworded, 1) != prompt_rule_sha256(base, 1)
    with pytest.raises(KeyError):
        prompt_rule_text(base, 3)
