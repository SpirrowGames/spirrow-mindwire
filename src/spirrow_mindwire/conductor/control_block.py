"""The structured ``tier_c`` post field (T-tierc-declaration-structured-field, PR-A).

Design: Bohr msg-12094 (v2) as amended by msg-12096 (v3), msg-12098 (v4), msg-12100 (v5) and
msg-12102 (v6); Einstein's round-6 go (no open objection).

During the migration the field is a **mechanical copy of the body**, never a second source of
truth. The gateway builds it from the control block (the run of keyword lines directly above the
final ``NEXT:``), and only from lines the existing G1 predicate already counts, so a field label is
always a label the body's whole-body scan (:func:`~.handoff.declares_tier_c`) also finds (pinned by
``tests/test_control_block.py::test_inclusion_property``). PR-B makes the field a routing
input only on the closing side: :func:`effective_tier_c` is the body's whole-body scan OR a
stored field that is ``DECLARED`` / ``UNREADABLE``, so the field can close G1 /
``TIER_C_CONFLICT`` but never open them (msg-12094 §C PR-B, msg-12438 condition 1).

Shape (msg-12094 §B, ``kind`` dropped per Obj-1-2)::

    {"v": 1, "labels": [...], "ask": str | None,
     "security_basis": {"mode": "widen" | "exposure", "text": str} | None}

* field absent — this post carries no structured declaration (msg-12096 Obj-2-5; the body may
  still declare, e.g. with ``send_tier_c`` off)
* ``labels == []`` — the control block holds ``TIER-C-CHECK: none`` and no ``TIER-C:`` line
* ``labels`` non-empty — a declaration
"""

from __future__ import annotations

import logging
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from ..tier_c_admission_gate import SECURITY_BASIS_KINDS, check_security_basis
from .handoff import (
    _STOP_KEYWORD_RE,
    _TIER_C_LABEL_RE,
    TIER_C_CHECK_NONE,
    _control_next_matches,
    _fenced_line_starts,
    _is_control_candidate,
    _is_stop_done,
    _last_meaningful_line,
    declares_tier_c,
    normalise_tier_c_label,
)

TIER_C_FIELD_VERSION = 1
"""The only ``v`` this side writes or reads as readable."""

#: Upper bound on one label / the ``ask`` text / the ``security_basis.text``, in characters.
#: msg-12096 Obj-2-3 (1): never smaller than the post-body limit, so a line the body accepts always
#: fits the field. The body limit is Magickit's to state; this value is the one the Magickit PR must
#: match (the shared fixture ``tests/data/tier_c_field_schema_cases.json`` pins both sides, §E-14a).
FIELD_TEXT_MAX_CHARS = 65_536

#: The control-block keywords (Bohr msg-12092 §1; the five taught in the PR-A prompt sentence plus
#: ``BLOCKED-ON``, which sits directly above its wake ``NEXT:``). A blank or any other line ends the
#: block (§E-7).
CONTROL_BLOCK_KEYWORDS: tuple[str, ...] = (
    "SECURITY-BASIS",
    "TIER-C-CHECK",
    "BLOCKED-ON",
    "HUMAN-TASK",
    "TIER-C",
    "ASK",
)
_KEYWORD_RE = re.compile(
    r"\A\s*(?P<kw>"
    + "|".join(re.escape(k) for k in CONTROL_BLOCK_KEYWORDS)
    + r")\s*:(?P<rest>.*)\Z",
    re.IGNORECASE | re.DOTALL,
)
# A line that *looks like* a ``TIER-C:`` line (not ``TIER-C-CHECK:``). §D classifies every such
# line of the body; the ones the G1 regex rejects are ``unparseable``.
_TIER_C_LINE_LOOSE_RE = re.compile(r"\A[\s>*_`]*TIER-C\s*:", re.IGNORECASE)


class TierCInclusionViolation(RuntimeError):  # noqa: N818 - the design names it (msg-12098 Obj-3-5)
    """The built field names a label the body's whole-body G1 scan does not find.

    Raised by an explicit ``if`` (never ``assert``, so ``python -O`` keeps it — msg-12098 Obj-3-5;
    pinned by ``tests/test_control_block.py::test_inclusion_violation_survives_python_O``). The
    gateway lets it propagate, so nothing is posted.
    """


def _g1_label(line: str) -> str | None:
    """The normalised label when ``line`` satisfies the G1 predicate, else ``None``."""
    match = _TIER_C_LABEL_RE.match(line)
    return normalise_tier_c_label(match.group("label")) if match is not None else None


def body_tier_c_labels(body: str) -> list[str]:
    """Every label the existing whole-body G1 scan finds (``body.splitlines()``, same regex)."""
    return [lbl for lbl in (_g1_label(line) for line in body.splitlines()) if lbl is not None]


@dataclass(frozen=True)
class ControlBlock:
    """The keyword lines directly above the final ``NEXT:``, top to bottom, with their offsets
    (0-based index into ``body.splitlines()``)."""

    lines: tuple[tuple[int, str], ...]


def _final_control_offset(body: str) -> int | None:
    """Start offset of the final control line: a ``STOP: done`` terminal (the last meaningful
    line, outside any fence) or else the last control ``NEXT:`` (msg-12092 §1)."""
    last = _last_meaningful_line(body)
    if last is not None:
        start, text = last
        stop = _STOP_KEYWORD_RE.match(text) if _is_control_candidate(text) else None
        fenced = ("```" in body or "~~~" in body) and start in _fenced_line_starts(body)
        if stop is not None and _is_stop_done(stop) and not fenced:
            return start
    matches = _control_next_matches(body)
    return matches[-1].start() if matches else None


def control_block(body: str) -> ControlBlock | None:
    """The control block, or ``None`` when the body has no final control line.

    Lines are split with ``splitlines()`` — the same boundaries as the G1 scan (msg-12094 §C) —
    and the block is the unbroken run of :data:`CONTROL_BLOCK_KEYWORDS` lines ending on the line
    directly above the final control line (``NEXT:``, or a terminal ``STOP: done``). It extracts
    by position only (msg-12094 Obj-1-9): an example whose
    last line is a keyword line directly above the real ``NEXT:`` is taken in too.
    """
    anchor = _final_control_offset(body)
    if anchor is None:
        return None
    above = body[:anchor].splitlines()
    picked: list[tuple[int, str]] = []
    for idx in range(len(above) - 1, -1, -1):
        if _KEYWORD_RE.match(above[idx]) is None:
            break
        picked.append((idx, above[idx]))
    picked.reverse()
    return ControlBlock(tuple(picked))


@dataclass(frozen=True)
class TierCParse:
    """What the gateway may send for one body.

    Exactly one of three: ``field`` set (send it), ``skip_reason`` set (the block says something
    the field cannot represent — post the body alone, record ``field_skipped:<reason>``), or both
    ``None`` (the block says nothing about Tier-C: no field, nothing to record).
    """

    field: dict[str, Any] | None = None
    skip_reason: str | None = None


def parse_tier_c(body: str) -> TierCParse:
    """Build the ``tier_c`` field from the control block (msg-12096 Obj-2-1 (a), Obj-2-3 (2)).

    A ``TIER-C:`` line becomes a label only when it satisfies the G1 predicate
    (``_TIER_C_LABEL_RE``, the regex :func:`~.handoff.declares_tier_c` applies per line). A block
    the field cannot represent whole is skipped whole — a partial field would claim something the
    body does not (Obj-2-3 (2)).
    """
    block = control_block(body)
    if block is None or not block.lines:
        return TierCParse()
    labels: list[str] = []
    checks: list[str] = []
    asks: list[str] = []
    bases: list[str] = []
    for _, line in block.lines:
        m = _KEYWORD_RE.match(line)
        if m is None:  # control_block only picks matching lines
            continue
        kw = m.group("kw").upper()
        rest = m.group("rest").strip()
        if kw == "TIER-C":
            label = _g1_label(line)
            if label is None:
                return TierCParse(skip_reason="tier_c_line_grammar")
            if label not in labels:
                labels.append(label)
        elif kw == "TIER-C-CHECK":
            checks.append(rest)
        elif kw == "ASK":
            asks.append(rest)
        elif kw == "SECURITY-BASIS":
            bases.append(line)
    if not labels and not checks:
        return TierCParse()
    # A ``TIER-C-CHECK:`` value other than ``none`` is not representable, with or without labels:
    # dropping it while sending the labels would hide part of the block (PR #729 gate round 1).
    # ``TIER-C-CHECK: none`` beside a ``TIER-C:`` line is the declared state (msg-12094 §B: "制御
    # ブロックに `TIER-C:` と `TIER-C-CHECK: none` の両方があるときは、宣言ありにします").
    if any(c.casefold() != TIER_C_CHECK_NONE for c in checks):
        return TierCParse(skip_reason="tier_c_check_value")
    if len(asks) > 1:
        return TierCParse(skip_reason="ask_multiple")
    if asks and not asks[0]:
        return TierCParse(skip_reason="ask_empty")
    if len(bases) > 1:
        return TierCParse(skip_reason="security_basis_multiple")
    basis: dict[str, str] | None = None
    if bases:
        checked = check_security_basis(bases[0])
        if checked.reason is not None or checked.kind is None:
            return TierCParse(skip_reason="security_basis_grammar")
        text = bases[0].split(":", 1)[1].strip()[len(checked.kind) :].strip()
        basis = {"mode": checked.kind, "text": text}
    # Only ``TIER-C-CHECK: none`` lines: the checked-none state. Attachments on a checked-none are
    # not representable (msg-12094 §B: labels == [] ⇒ ask and security_basis null).
    if not labels and (asks or basis is not None):
        return TierCParse(skip_reason="checked_none_with_attachments")
    candidate: dict[str, Any] = {
        "v": TIER_C_FIELD_VERSION,
        "labels": labels,
        "ask": asks[0] if asks else None,
        "security_basis": basis,
    }
    problem = validate_tier_c_field(candidate)
    if problem is not None:
        return TierCParse(skip_reason=problem)
    return TierCParse(field=candidate)


def validate_tier_c_field(value: object) -> str | None:
    """The shared schema (msg-12094 §A; §E-14a). ``None`` when valid, else a reason token.

    Magickit applies the same checks; ``tests/data/tier_c_field_schema_cases.json`` is the fixture
    both sides run.
    """
    if not isinstance(value, Mapping):
        return "not_object"
    if set(value) != {"v", "labels", "ask", "security_basis"}:
        return "keys"
    # Integer only: JSON ``true`` and ``1.0`` both compare equal to 1 in Python, and neither is
    # the version (fixture cases ``bool_version`` / ``float_version``).
    if type(value["v"]) is not int or value["v"] != TIER_C_FIELD_VERSION:
        return "version"
    labels = value["labels"]
    if not isinstance(labels, list) or not all(isinstance(x, str) for x in labels):
        return "labels_type"
    for label in labels:
        if len(label) > FIELD_TEXT_MAX_CHARS:
            return "label_too_long"
        if _g1_label("TIER-C: " + label) != label:
            return "label_grammar"
    ask = value["ask"]
    if ask is not None and (not isinstance(ask, str) or not ask.strip()):
        return "ask_type"
    if isinstance(ask, str) and len(ask) > FIELD_TEXT_MAX_CHARS:
        return "ask_too_long"
    basis = value["security_basis"]
    if basis is not None:
        if not isinstance(basis, Mapping) or set(basis) != {"mode", "text"}:
            return "security_basis_type"
        if basis["mode"] not in SECURITY_BASIS_KINDS:
            return "security_basis_mode"
        text = basis["text"]
        if not isinstance(text, str) or not text.strip():
            return "security_basis_text"
        if len(text) > FIELD_TEXT_MAX_CHARS:
            return "security_basis_too_long"
    if not labels and (ask is not None or basis is not None):
        return "checked_none_with_attachments"
    return None


def check_inclusion(body: str, tier_c: Mapping[str, Any]) -> None:
    """Raise :class:`TierCInclusionViolation` when a field label is not a body G1 label.

    msg-12096 Obj-2-3 (3) / msg-12098 Obj-3-5: an explicit check, not ``assert``.
    """
    body_labels = set(body_tier_c_labels(body))
    missing = [lbl for lbl in tier_c.get("labels", []) if lbl not in body_labels]
    if missing:
        raise TierCInclusionViolation(
            f"tier_c labels {missing!r} are not found by the body's G1 scan; refusing to post"
        )


# ---- read side --------------------------------------------------------------------------- #


class FieldState(StrEnum):
    """:func:`field_state` — the field alone (msg-12096 Obj-2-5)."""

    ABSENT = "absent"
    CHECKED_NONE = "checked_none"
    DECLARED = "declared"
    UNREADABLE = "unreadable"


def field_state(value: object) -> FieldState:
    """The state of a stored ``tier_c`` value (``None`` = absent).

    A malformed value is :attr:`FieldState.UNREADABLE`, never silently "none" (msg-12094 §B).
    """
    if value is None:
        return FieldState.ABSENT
    if validate_tier_c_field(value) is not None:
        return FieldState.UNREADABLE
    if not isinstance(value, Mapping):  # validate_tier_c_field already refused it
        return FieldState.UNREADABLE
    return FieldState.DECLARED if value["labels"] else FieldState.CHECKED_NONE


_log = logging.getLogger(__name__)

#: The field states that count as a declaration for G1 / ``TIER_C_CONFLICT`` (msg-12094 §B:
#: ``UNREADABLE`` closes, the fail-closed side).
FIELD_DECLARES = frozenset({FieldState.DECLARED, FieldState.UNREADABLE})


def field_declares(value: object, *, msg_id: str = "") -> bool:
    """Does a stored ``tier_c`` value (``None`` = absent) count as a declaration?

    ``UNREADABLE`` counts and is logged as an error, never silently read as "none" (msg-12094
    §B). ``CHECKED_NONE`` does not count, and it never cancels a body declaration: callers OR
    this with the body scan (:func:`effective_tier_c`). Pinned by
    ``tests/test_control_block_pr_b.py::test_field_states_for_g1``.
    """
    state = field_state(value)
    if state is FieldState.UNREADABLE:
        _log.error(
            "tier_c field unreadable (%s) on %s; counted as declared",
            validate_tier_c_field(value),
            msg_id or "<no msg_id>",
        )
    return state in FIELD_DECLARES


def effective_tier_c(msg: Mapping[str, Any]) -> bool:
    """G1 / ``TIER_C_CONFLICT``'s migration reading of one stored message (msg-12094 §C PR-B).

    Declared iff the body's whole-body scan (:func:`~.handoff.declares_tier_c`, unchanged) OR the
    stored ``tier_c`` field is ``DECLARED`` / ``UNREADABLE``. The body scan is never narrowed
    (msg-12438 condition 1): pinned by
    ``tests/test_control_block_pr_b.py::test_effective_tier_c_combinations``.

    The field is judged first, so an ``UNREADABLE`` field is logged even when the body declares
    on its own (PR #774 gate round 1): pinned by
    ``tests/test_control_block_pr_b.py::test_unreadable_field_logged_beside_a_declaring_body``.
    """
    field = field_declares(msg.get("tier_c"), msg_id=str(msg.get("msg_id") or ""))
    return declares_tier_c(str(msg.get("content") or "")) or field


# ---- observation (§D) --------------------------------------------------------------------- #


class LineClass(StrEnum):
    """Per body ``TIER-C:`` line (msg-12094 §D, msg-12096 Obj-2-2, msg-12100)."""

    IN_FIELD = "in_field"
    OUTSIDE_BLOCK = "outside_block"
    LABEL_MISMATCH = "label_mismatch"
    UNPARSEABLE = "unparseable"
    FIELD_ABSENT = "field_absent"


class AbsentReason(StrEnum):
    """Why an in-block declaration has no field (msg-12100 table)."""

    FLAG_OFF = "not_sent:flag_off"
    FIELD_SKIPPED = "not_sent:field_skipped"
    SENT_LOST = "sent_lost"
    UNATTRIBUTED = "unattributed"


#: The send-record verdicts the gateway writes after a successful response (msg-12100).
VERDICT_SENT = "sent"
VERDICT_FLAG_OFF = "flag_off"
VERDICT_FIELD_SKIPPED_PREFIX = "field_skipped:"


def absent_reason(send_verdict: str | None) -> AbsentReason:
    """Map the send record for this ``msg_id`` (``None`` = no record) to the absent reason."""
    if send_verdict is None:
        return AbsentReason.UNATTRIBUTED
    if send_verdict == VERDICT_FLAG_OFF:
        return AbsentReason.FLAG_OFF
    if send_verdict.startswith(VERDICT_FIELD_SKIPPED_PREFIX):
        return AbsentReason.FIELD_SKIPPED
    if send_verdict == VERDICT_SENT:
        return AbsentReason.SENT_LOST
    return AbsentReason.UNATTRIBUTED


@dataclass(frozen=True)
class LineObservation:
    position: int
    label: str | None
    cls: LineClass
    absent_reason: AbsentReason | None = None


@dataclass(frozen=True)
class TierCObservation:
    """One stored post compared against its own body (msg-12094 §D). No body text is copied."""

    field_state: FieldState
    lines: tuple[LineObservation, ...]
    field_only: tuple[str, ...] = ()
    ask_match: bool | None = None
    security_basis_match: bool | None = None
    errors: tuple[str, ...] = field(default=())


def observe(body: str, stored: object, send_verdict: str | None) -> TierCObservation:
    """Classify every body ``TIER-C:`` line against the stored field (§D).

    ``send_verdict`` is the gateway's record for this post's ``msg_id`` (``None`` when there is
    none — msg-12100: a missing record is ``unattributed``, never guessed to be a direct post).
    ``field_only`` and ``sent_lost`` are errors (msg-12094 §D, msg-12100).
    """
    state = field_state(stored)
    labels: list[str] = (
        list(stored["labels"])  # type: ignore[index]
        if state in (FieldState.DECLARED, FieldState.CHECKED_NONE)
        else []
    )
    block = control_block(body)
    in_block = {idx for idx, _ in block.lines} if block is not None else set()
    observations: list[LineObservation] = []
    errors: list[str] = []
    for idx, line in enumerate(body.splitlines()):
        if _TIER_C_LINE_LOOSE_RE.match(line) is None:
            continue
        label = _g1_label(line)
        if label is None:
            observations.append(LineObservation(idx, None, LineClass.UNPARSEABLE))
        elif idx not in in_block:
            observations.append(LineObservation(idx, label, LineClass.OUTSIDE_BLOCK))
        elif state is FieldState.ABSENT:
            reason = absent_reason(send_verdict)
            observations.append(LineObservation(idx, label, LineClass.FIELD_ABSENT, reason))
        elif label in labels:
            observations.append(LineObservation(idx, label, LineClass.IN_FIELD))
        else:
            observations.append(LineObservation(idx, label, LineClass.LABEL_MISMATCH))
    # Loss is a property of the post, not of a line: a sent checked-none field has no ``TIER-C:``
    # line to visit, and a field with two labels is still one lost field (PR #729 gate round 1).
    if state is FieldState.ABSENT and absent_reason(send_verdict) is AbsentReason.SENT_LOST:
        errors.append("sent_lost")
    body_labels = set(body_tier_c_labels(body))
    field_only = tuple(lbl for lbl in labels if lbl not in body_labels)
    if field_only:
        errors.append("field_only")
    if state is FieldState.UNREADABLE:
        errors.append("unreadable")
    ask_match: bool | None = None
    basis_match: bool | None = None
    if state in (FieldState.DECLARED, FieldState.CHECKED_NONE):
        expected = parse_tier_c(body).field
        stored_map: Mapping[str, Any] = stored  # type: ignore[assignment]
        ask_match = expected is not None and expected["ask"] == stored_map["ask"]
        basis_match = (
            expected is not None and expected["security_basis"] == stored_map["security_basis"]
        )
    return TierCObservation(
        field_state=state,
        lines=tuple(observations),
        field_only=field_only,
        ask_match=ask_match,
        security_basis_match=basis_match,
        errors=tuple(errors),
    )


__all__ = [
    "CONTROL_BLOCK_KEYWORDS",
    "FIELD_TEXT_MAX_CHARS",
    "TIER_C_FIELD_VERSION",
    "VERDICT_FIELD_SKIPPED_PREFIX",
    "VERDICT_FLAG_OFF",
    "VERDICT_SENT",
    "AbsentReason",
    "ControlBlock",
    "FieldState",
    "LineClass",
    "LineObservation",
    "TierCInclusionViolation",
    "TierCObservation",
    "TierCParse",
    "absent_reason",
    "body_tier_c_labels",
    "check_inclusion",
    "control_block",
    "field_state",
    "observe",
    "parse_tier_c",
    "validate_tier_c_field",
]
