# ruff: noqa: RUF001 -- the rows quote the source document verbatim, full-width brackets included.
"""Which composer prompt rule carries which rule of the question etiquette.

Thread T-decision-composer-prompt-v4-question-etiquette, design rev.2 §4 (msg-12836)
as cut by rev.3 §4 (msg-12838), re-checked against v1.2 in msg-13949 and reworded for
prompt v5 (msg-13950, msg-13952, msg-13955). The question etiquette's source document
(spirrow-docs ``docs/platform/question-etiquette.md``, id ``platform:question-etiquette``,
v1.2) lives in another repository. Drift has two sides; only the first is automatic today:

* **Prompt side** (always in CI): each row pins the sha256 of one numbered rule of
  ``_SYSTEM_PROMPT`` (the newest prompt, v5), normalised by :func:`prompt_rule_text`.
  Changing a rule's wording changes its row, so a review sees which etiquette mapping
  moved. Pinned by ``tests/test_etiquette_norms.py::test_prompt_rule_shas_match_the_table``.
* **Source side** (comparator only, not run automatically): :mod:`.etiquette_source_check`
  compares a sha256 the caller supplies for the whole document with
  :data:`.etiquette_source_check.PINNED_SOURCE_SHA256`. ``drift`` means re-check these
  rows against the source and move the pin. Nothing in this repository loads the
  canonical document for this check or fails a gate on its verdict yet: CI has no docs
  clone, so a change to the source is not caught by any test (PR #762 gate round 1,
  Obj-1-6, fix_cut). The pin was last compared by hand in msg-13949.

Each row's :attr:`EtiquetteNorm.source_section_basis` quotes the source v1.2 text the
row was checked against (msg-13949; source @ ``66bdf9beb369``).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

SOURCE_DOC_ID = "platform:question-etiquette"
SOURCE_DOC_PATH = "docs/platform/question-etiquette.md"
SOURCE_DOC_VERSION = "1.2"


@dataclass(frozen=True)
class EtiquetteNorm:
    """One row: a prompt rule and the etiquette rule it is meant to carry."""

    prompt_rule: int
    """The rule's number in ``_SYSTEM_PROMPT``'s "Hard rules"."""

    prompt_rule_sha256: str
    """sha256 of :func:`prompt_rule_text` for that rule."""

    etiquette_rule: str
    """The etiquette rule, with the conditions under which it applies."""

    source_section: str | None
    """The source sections the rule carries."""

    source_section_basis: str
    """The source v1.2 text the row was checked against, quoted."""


ETIQUETTE_NORMS: tuple[EtiquetteNorm, ...] = (
    EtiquetteNorm(
        prompt_rule=5,
        prompt_rule_sha256="9655d9438711b083a0aed9af2c02515d62520aff60c35044a1470a4dd50d036b",
        etiquette_rule=(
            "A recommendation is required; without one, an ordinary question is referred "
            "back. Exceptions: a question under 六ヶ条 (tier_c) goes to the person with "
            "recommendation_absent kind tier_c_unwritable; an estimate with its basis may "
            "stand in for a measurement that is not proportionate. The §6 exception for a "
            "request only for a person's work or for information is not a card here: such a "
            "request has no two options (PR #762 gate round 1, Obj-1-5, fix_cut)."
        ),
        source_section="§5, §6, §0, §3",
        source_section_basis=(
            "§5 「推奨とその理由を必ず付ける。推奨が書けないなら、まだ聞く段階ではない」; "
            "§6 「六ヶ条に当たる問いは、以下の差し戻し規則に優先して人に通す（§0）」 and "
            "「推奨の無い問いは差し戻す（§5）。ただし、人にしかできない作業または情報の提供を"
            "依頼するだけの場合、推奨は不要とする。」; §5 「実測自体が §3 の釣り合いを満たさない"
            "ときは、見込みと根拠を書いて聞いてよい」"
        ),
    ),
    EtiquetteNorm(
        prompt_rule=11,
        prompt_rule_sha256="918333f7e2c92fce62fad0ee3308199f8eaa30cc8ea486ebe6c810bf0e434d1c",
        etiquette_rule=(
            "Ask for a goal or a trade-off between results, not a choice of means; rewrite "
            "a means question into results, refer it back when the goal is in the tail, or "
            "ask for the goal. On tier_c the question is never referred back: it is rewritten "
            "only if the original decision and its cost or scope survive, else asked as is."
        ),
        source_section="§6, §4, §0",
        source_section_basis=(
            "§6 「到達点の形に書き直せるなら書き直す（§4）」「書き直せず、到達点も分かって"
            "いるなら、判断不要として差し戻す」; §4 「問いは手段ではなく、到達点の形で書く」; "
            "§0 「六ヶ条のいずれかに当たるものは、手段の選択であっても必ず人に聞く」"
        ),
    ),
    EtiquetteNorm(
        prompt_rule=12,
        prompt_rule_sha256="aca37afd7c8d8a1d56bc4348266a51e688ae9aee93ea02699b4833e4b038a309",
        etiquette_rule=(
            "Write gain and loss in terms a non-specialist can weigh: "
            "the user's experience, cost, schedule."
        ),
        source_section="§5",
        source_section_basis=(
            "§5 「専門知識がなくても判断できる言葉で書く（プレイヤーの体験・費用・日程に翻訳"
            "する）」「選択肢ごとに、得られる結果と失う結果を同じ観点で書く」"
        ),
    ),
)


_RULE_START = re.compile(r"^(\d+)\. ", re.MULTILINE)
_RULES_END = "\nOUTPUT SHAPE"


def prompt_rule_text(prompt: str, rule: int) -> str:
    """The text of numbered rule ``rule`` of ``prompt``, normalised.

    The rule runs from the line starting ``"<rule>. "`` to the next numbered rule or to
    the ``OUTPUT SHAPE`` heading. Normalisation strips trailing whitespace from every
    line and blank lines at both ends, so only a wording change moves the sha.
    Raises ``KeyError`` when the prompt has no such rule.
    """
    end_of_rules = prompt.find(_RULES_END)
    body = prompt if end_of_rules < 0 else prompt[:end_of_rules]
    starts = [(int(m.group(1)), m.start()) for m in _RULE_START.finditer(body)]
    for i, (number, pos) in enumerate(starts):
        if number == rule:
            stop = starts[i + 1][1] if i + 1 < len(starts) else len(body)
            lines = [line.rstrip() for line in body[pos:stop].splitlines()]
            return "\n".join(lines).strip("\n")
    raise KeyError(rule)


def prompt_rule_sha256(prompt: str, rule: int) -> str:
    return hashlib.sha256(prompt_rule_text(prompt, rule).encode("utf-8")).hexdigest()


__all__ = [
    "ETIQUETTE_NORMS",
    "SOURCE_DOC_ID",
    "SOURCE_DOC_PATH",
    "SOURCE_DOC_VERSION",
    "EtiquetteNorm",
    "prompt_rule_sha256",
    "prompt_rule_text",
]
