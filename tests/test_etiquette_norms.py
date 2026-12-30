"""The composer prompt rules that carry the question etiquette stay pinned.

Thread T-decision-composer-prompt-v4-question-etiquette, rev.2/rev.3 §4 (msg-12836,
msg-12838); rows re-checked against source v1.2 for prompt v5 (msg-13949, msg-13955).
Prompt side only: the source side is ``tests/test_etiquette_source_check.py``.
"""

from __future__ import annotations

import pytest

from spirrow_mindwire.decision_request.claude_code import _SYSTEM_PROMPT, _SYSTEM_PROMPT_V4
from spirrow_mindwire.decision_request.etiquette_norms import (
    ETIQUETTE_NORMS,
    EtiquetteNorm,
    prompt_rule_sha256,
    prompt_rule_text,
)


@pytest.mark.parametrize("norm", ETIQUETTE_NORMS, ids=lambda n: f"rule-{n.prompt_rule}")
def test_prompt_rule_shas_match_the_table(norm: EtiquetteNorm) -> None:
    assert prompt_rule_sha256(_SYSTEM_PROMPT, norm.prompt_rule) == norm.prompt_rule_sha256, (
        f"prompt rule {norm.prompt_rule} changed: update its ETIQUETTE_NORMS row and say in "
        "the PR which etiquette rule the new wording carries"
    )


def test_table_covers_the_three_etiquette_rules() -> None:
    assert sorted(n.prompt_rule for n in ETIQUETTE_NORMS) == [5, 11, 12]


def test_source_side_is_explicit_about_its_evidence() -> None:
    # Prompt-sha stability alone proves nothing about the document (PR #720 gate round
    # 1, Obj-1-14). Each row names its sections and quotes the source text it was checked
    # against (msg-13947 Obj-2-1); the document digest lives in etiquette_source_check.
    for norm in ETIQUETTE_NORMS:
        assert norm.source_section
        assert "「" in norm.source_section_basis
    assert "source_section_sha256" not in EtiquetteNorm.__dataclass_fields__
    assert "source_status" not in EtiquetteNorm.__dataclass_fields__


def test_rule_text_is_bounded_by_the_next_rule_and_output_shape() -> None:
    five = prompt_rule_text(_SYSTEM_PROMPT, 5)
    assert five.startswith("5. In shape H a recommendation is REQUIRED")
    assert "6. Declare" not in five
    twelve = prompt_rule_text(_SYSTEM_PROMPT, 12)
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


def test_v5_rewords_only_rules_5_and_11_of_v4() -> None:
    # msg-13955: v5 is v4 with rules 5 and 11 reworded; rule 12 is carried unchanged.
    # PR #762 gate round 1, Obj-1-9: compare all twelve numbered rules, not just 5/11/12.
    changed = {
        rule
        for rule in range(1, 13)
        if prompt_rule_sha256(_SYSTEM_PROMPT, rule) != prompt_rule_sha256(_SYSTEM_PROMPT_V4, rule)
    }
    assert changed == {5, 11}
