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


def canonical_headings(canonical_text: str) -> frozenset[str]:
    """Every Markdown heading line of *canonical_text*, ``#`` marks and outer whitespace removed."""
    headings = set()
    for line in canonical_text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            headings.add(stripped.lstrip("#").strip())
    headings.discard("")
    return frozenset(headings)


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
