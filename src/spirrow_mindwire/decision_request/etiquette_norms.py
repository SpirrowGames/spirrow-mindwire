"""Which composer-v4 prompt rule carries which rule of the question etiquette.

Thread T-decision-composer-prompt-v4-question-etiquette, design rev.2 §4 (msg-12836)
as cut by rev.3 §4 (msg-12838). The question etiquette's source document
(spirrow-docs ``docs/platform/question-etiquette.md``, id ``platform:question-etiquette``,
v1.1) lives in another repository. Nothing reads it at run time. Drift is caught on
two sides instead:

* **Prompt side** (always in CI): each row pins the sha256 of one numbered rule of
  ``_SYSTEM_PROMPT_V4``, normalised by :func:`prompt_rule_text`. Changing a rule's
  wording changes its row, so a review sees which etiquette mapping moved. Pinned by
  ``tests/test_etiquette_norms.py::test_prompt_rule_shas_match_the_table``.
* **Source side** (development PC and the loop host's preflight, skipped in CI): the
  sha of each whole cited section of the source, reported as ``match`` / ``drift`` /
  ``unreadable``. That check is NOT built yet.

The source-side columns are deliberately EMPTY. The implementer who wrote this table
could not read the source document, so neither the section each rule maps to (beyond
what msg-12790 states) nor any section sha has been taken from it. Each such cell is
``None`` with :data:`SOURCE_UNVERIFIED` as its status; whoever can read the document
fills them in, quoting it, and the PR gate checks the quotes (rev.2 §4).
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

SOURCE_DOC_ID = "platform:question-etiquette"
SOURCE_DOC_PATH = "docs/platform/question-etiquette.md"
SOURCE_DOC_VERSION = "1.1"

SOURCE_UNVERIFIED = "unverified"
"""Status of a source-side cell nobody has yet checked against the document."""


@dataclass(frozen=True)
class EtiquetteNorm:
    """One row: a prompt rule and the etiquette rule it is meant to carry."""

    prompt_rule: int
    """The rule's number in ``_SYSTEM_PROMPT_V4``'s "Hard rules"."""

    prompt_rule_sha256: str
    """sha256 of :func:`prompt_rule_text` for that rule."""

    etiquette_rule: str
    """The etiquette rule, in the words of the request (msg-12790), not the document's."""

    source_section: str | None
    """The source section id, only where msg-12790 names it for this rule."""

    source_section_basis: str
    """Where :attr:`source_section` comes from, or why it is empty."""

    source_section_sha256: str | None = None
    """Normalised sha of the whole source section. Not read: always ``None`` for now."""

    source_status: str = SOURCE_UNVERIFIED


ETIQUETTE_NORMS: tuple[EtiquetteNorm, ...] = (
    EtiquetteNorm(
        prompt_rule=5,
        prompt_rule_sha256="96f3d7ebcefd84f7320a1aaaaac3b1e8dea90f8e946ac7e94dbab379620bc535",
        etiquette_rule="A recommendation is required; without one, the card is referred back.",
        source_section="§5",
        source_section_basis="msg-12790: 「問いの作法 §5 では推奨は必須」",
    ),
    EtiquetteNorm(
        prompt_rule=11,
        prompt_rule_sha256="ee95926aafe28bf891fa83c083001127d8311ff4b65de0eab0efaa71442f0145",
        etiquette_rule=(
            "Ask for a goal or a trade-off between results, not a choice of means; "
            "rewrite a means question into results, or refer it back."
        ),
        source_section=None,
        source_section_basis=(
            "msg-12790 cites §5 and §6 together for items 1-3 and does not say which "
            "section holds this rule; the document was not read"
        ),
    ),
    EtiquetteNorm(
        prompt_rule=12,
        prompt_rule_sha256="aca37afd7c8d8a1d56bc4348266a51e688ae9aee93ea02699b4833e4b038a309",
        etiquette_rule=(
            "Write gain and loss in terms a non-specialist can weigh: "
            "the user's experience, cost, schedule."
        ),
        source_section=None,
        source_section_basis=(
            "msg-12790 cites §5 and §6 together for items 1-3 and does not say which "
            "section holds this rule; the document was not read"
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
    "SOURCE_UNVERIFIED",
    "EtiquetteNorm",
    "prompt_rule_sha256",
    "prompt_rule_text",
]
