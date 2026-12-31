"""D-3d reply checks (thread T-question-etiquette-obligations-and-jev, Bohr msg-12875)."""

from __future__ import annotations

import json

import pytest

from spirrow_mindwire.decider import etiquette_verdict
from spirrow_mindwire.decider.etiquette_verdict import (
    EtiquetteVerdict,
    canonical_headings,
    check_reply,
)

CANON = "# 問いの作法\n\n## 5. トレードオフを聞くとき\n本文\n### \n"
ASK = "計測はフレーム数で行いますか、実時間で行いますか"


def _reply(**kw: object) -> str:
    base: dict[str, object] = {
        "verdict": "violates",
        "requirement": "5. トレードオフを聞くとき",
        "span": "フレーム数で行いますか",
    }
    base.update(kw)
    return json.dumps(base, ensure_ascii=False)


def test_canonical_headings_strip_marks_and_drop_empty() -> None:
    assert canonical_headings(CANON) == {"問いの作法", "5. トレードオフを聞くとき"}


def test_accepts_violates_with_real_heading_and_span() -> None:
    got = check_reply(_reply(), canonical_text=CANON, ask=ASK)
    assert got.verdict is EtiquetteVerdict.VIOLATES
    assert got.requirement == "5. トレードオフを聞くとき"


@pytest.mark.parametrize("verdict", ["conforms", "unjudgeable"])
def test_non_violation_needs_no_heading_or_span(verdict: str) -> None:
    got = check_reply(
        _reply(verdict=verdict, requirement="", span=""), canonical_text=CANON, ask=ASK
    )
    assert got.verdict.value == verdict


@pytest.mark.parametrize(
    ("raw", "reason"),
    [
        ('{"verdict":"conforms","verdict":"violates","requirement":"","span":""}', "duplicate_key"),
        ("not json", "not_json"),
        ("[1, 2]", "not_object"),
        ('{"verdict":"conforms","requirement":""}', "keys"),
        (_reply(extra="x"), "keys"),
        (_reply(span=1), "value_type"),
        (_reply(verdict="maybe"), "verdict_value"),
        (_reply(requirement="5. トレードオフ"), "requirement_not_heading"),
        (_reply(requirement="## 5. トレードオフを聞くとき"), "requirement_not_heading"),
        (_reply(span="   "), "span_blank"),
        (_reply(span="ASK にない文"), "span_not_in_ask"),
    ],
)
def test_check_reply_refuses(raw: str, reason: str) -> None:
    got = check_reply(raw, canonical_text=CANON, ask=ASK)
    assert got.verdict is EtiquetteVerdict.UNJUDGEABLE
    assert got.reason == reason


def test_check_reply_exception_is_unjudgeable(monkeypatch: pytest.MonkeyPatch) -> None:
    def boom(_: str) -> frozenset[str]:
        raise RuntimeError("x")

    monkeypatch.setattr(etiquette_verdict, "canonical_headings", boom)
    got = check_reply(_reply(), canonical_text=CANON, ask=ASK)
    assert got.verdict is EtiquetteVerdict.UNJUDGEABLE
    assert got.reason == "check_error:RuntimeError"


def test_canonical_headings_grammar() -> None:
    """#799 Obj-1-5: ATX headings only, closing marks removed, fenced / indented code ignored."""
    text = (
        "## Example ##\n"
        "   ### Indented three ###   \n"
        "    # Indented four is code\n"
        "#hashtag\n"
        "```md\n# Fenced backtick\n```\n"
        "~~~~\n# Fenced tilde\n~~~\n# Still fenced\n~~~~\n"
        "#### C# notes #\n"
        "# After fences\n"
        "####### seven is text\n"
    )
    assert canonical_headings(text) == {
        "Example",
        "Indented three",
        "C# notes",
        "After fences",
    }


@pytest.mark.parametrize(
    "text",
    [
        "- ```python\n  # Example\n  ```\n\n## Actual requirement\n",
        "> ~~~\n> # Quoted code\n> ~~~\n",
        "1. ```\n   # Numbered\n   ```\n",
        "- > ```\n",
        # Obj-3-1: a fence on a list continuation line (4 spaces), and a tab-led fence.
        "- Example\n    ```python\n  # Fabricated requirement\n  ```\n\n## Actual requirement\n",
        "\t```\n# Tabbed\n```\n",
        # Obj-4-1: a fence on a 2- or 3-space list continuation line, and any indented fence.
        "- Example\n  ```python\n  example()\n\n## Actual requirement\n\n```\n# Fabricated\n```\n",
        "- Example\n   ```\n   example()\n   ```\n",
        " ```\n# One space\n```\n",
        "```\n# Code\n  ```\n",
    ],
)
def test_container_fence_is_unsupported(text: str) -> None:
    """#799 Obj-2-2: a fence opened inside a list item or block quote is outside the grammar."""
    assert etiquette_verdict.canonical_supported(text) is False


def test_plain_canonical_is_supported() -> None:
    text = "## Example ##\n- item\n> quote\n```md\n# Fenced\n```\n# After\n"
    assert etiquette_verdict.canonical_supported(text) is True
