"""Mechanical checks on the etiquette second stage's reply (D-3d).

Spec: thread T-question-etiquette-obligations-and-jev — Bohr msg-12875 D-3d (B18, A10), kept
unchanged by rev.5-rev.9 (msg-12901, msg-12903, msg-12905, msg-12907, msg-12909).

A reply counts as a violation only if it passes **every** check below; failing any one of them,
or raising during them, yields ``unjudgeable`` (fail-closed: the question still reaches a person).

* parsed with ``json.loads(..., object_pairs_hook=...)``; a duplicated key fails;
* the top level is an object whose key set is exactly ``{verdict, requirement, span}``, all
  values ``str``;
* ``verdict`` is one of the three values;
* for ``violates``: ``requirement`` equals a heading line of the canonical text with the ``#``
  marks and surrounding whitespace removed, and ``span`` is non-blank and a substring of the ASK.

What this guarantees is only that the cited heading and span exist (mechanical consistency).
Whether the violation is semantically right is checked by calibration (D-3f) and the shadow
comparison, not here (A10).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from enum import StrEnum
from typing import Any


class EtiquetteVerdict(StrEnum):
    CONFORMS = "conforms"
    VIOLATES = "violates"
    UNJUDGEABLE = "unjudgeable"


_KEYS = frozenset({"verdict", "requirement", "span"})


class _DuplicateKeyError(ValueError):
    pass


def _no_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise _DuplicateKeyError(key)
        out[key] = value
    return out


_ATX = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?[ \t]*$")
_ATX_CLOSE = re.compile(r"(?:^|[ \t]+)#+[ \t]*$")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")


def canonical_headings(canonical_text: str) -> frozenset[str]:
    """Every ATX heading of *canonical_text* (CommonMark), marks and outer whitespace removed.

    A heading is up to 3 spaces of indent, 1 to 6 ``#``, then a space/tab or the end of the line; an
    optional closing ``#`` run (after a space) is removed. Lines inside a ``` / ~~~ fenced block
    are code, not headings; a line indented 4+ spaces is code too, and ``#hashtag`` is text
    (#799 Obj-1-5). Pinned by ``tests/test_etiquette_verdict.py::test_canonical_headings_grammar``.
    """
    headings: set[str] = set()
    fence: str | None = None
    for line in canonical_text.splitlines():
        m = _FENCE.match(line)
        if fence is not None:
            if (
                m
                and m.group(1)[0] == fence[0]
                and len(m.group(1)) >= len(fence)
                and (not m.group(2).strip())
            ):
                fence = None
            continue
        if m and not (m.group(1)[0] == "`" and "`" in m.group(2)):
            fence = m.group(1)
            continue
        h = _ATX.match(line)
        if h is None:
            continue
        text = _ATX_CLOSE.sub("", h.group(2) or "").strip()
        if text:
            headings.add(text)
    return frozenset(headings)


_ANY_FENCE = re.compile(r"^[ \t]*(?:(?:>|[-*+]|\d{1,9}[.)])[ \t]*)*(`{3,}|~{3,})")


def canonical_supported(canonical_text: str) -> bool:
    """Whether *canonical_text* stays inside the heading grammar :func:`canonical_headings` reads.

    The only fence lines inside it start at column zero (no leading space or tab, no container
    marker). Any other line that carries a fence marker after leading whitespace or container
    markers (``- ```python``, ``> ~~~``, a list continuation line ``  ```python`` or
    ``    ```python``, a tab) is outside it: such a fence can belong to a list item and end
    implicitly with it, which the line scanner cannot see, so it cannot tell that code from
    headings. Such a document is treated as unavailable (D-3b row 3, existing delivery kept)
    rather than half-read (#799 Obj-2-2, Obj-3-1, Obj-4-1; deliberately conservative, so a
    literal such line inside a fenced example, or an indented closing fence, also makes the
    document unsupported). Pinned by
    ``tests/test_etiquette_verdict.py::test_container_fence_is_unsupported`` and
    ``tests/test_etiquette_factory.py::test_unsupported_canonical_is_unavailable``.
    """
    return not any(
        _ANY_FENCE.match(line) and line[0] not in "`~" for line in canonical_text.splitlines()
    )


@dataclass(frozen=True)
class CheckedReply:
    """The outcome of :func:`check_reply`; ``reason`` names the first failed check."""

    verdict: EtiquetteVerdict
    requirement: str = ""
    span: str = ""
    reason: str = ""


def _unjudgeable(reason: str) -> CheckedReply:
    return CheckedReply(EtiquetteVerdict.UNJUDGEABLE, reason=reason)


def check_reply(raw: str, *, canonical_text: str, ask: str) -> CheckedReply:
    """Apply D-3d to the model's raw reply text.

    Each failing check is pinned by ``tests/test_etiquette_verdict.py::test_check_reply_refuses``,
    and an exception inside the checks by
    ``tests/test_etiquette_verdict.py::test_check_reply_exception_is_unjudgeable``.
    """
    try:
        return _check(raw, canonical_text=canonical_text, ask=ask)
    except Exception as exc:  # any failure inside the checks is unjudgeable, never a send blocker
        return _unjudgeable(f"check_error:{type(exc).__name__}")


def _check(raw: str, *, canonical_text: str, ask: str) -> CheckedReply:
    try:
        obj = json.loads(raw, object_pairs_hook=_no_duplicates)
    except _DuplicateKeyError:
        return _unjudgeable("duplicate_key")
    except ValueError:
        return _unjudgeable("not_json")
    if not isinstance(obj, dict):
        return _unjudgeable("not_object")
    if set(obj) != _KEYS:
        return _unjudgeable("keys")
    if not all(isinstance(v, str) for v in obj.values()):
        return _unjudgeable("value_type")
    try:
        verdict = EtiquetteVerdict(obj["verdict"])
    except ValueError:
        return _unjudgeable("verdict_value")
    requirement: str = obj["requirement"]
    span: str = obj["span"]
    if verdict is EtiquetteVerdict.VIOLATES:
        if requirement not in canonical_headings(canonical_text):
            return _unjudgeable("requirement_not_heading")
        if not span.strip():
            return _unjudgeable("span_blank")
        if span not in ask:
            return _unjudgeable("span_not_in_ask")
    return CheckedReply(verdict, requirement=requirement, span=span)
