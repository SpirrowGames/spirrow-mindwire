"""The D-3b decision table of the question-etiquette second stage (rev.5 order, A14).

Spec: thread T-question-etiquette-obligations-and-jev, Bohr msg-12901 §D-3b. The first matching
row decides:

1. the first stage did not take the "CONFIRMED, deliver to the human" branch → as today, light
   is not called;
2. the head is a ``HUMAN-TASK:`` request, a ``RETRY:``, or ``TIER-C: unsure:goal?`` → deliver to
   the human, light is not called (``RETRY`` only records ``etiquette_retry=1``);
3. a call precondition fails — ``etiquette`` is off, the canonical text is unavailable, the halt
   is set, or the tier is not usable (D-3a-1) → deliver, light is not called;
4. deadline passed, error, backend mismatch / missing (D-3a-3), failed check, ``unjudgeable``
   → deliver (the mismatch halt and notification are :mod:`.etiquette_runner`'s);
5. a checked ``violates`` → bounce only when the existing ``mode`` **and** ``etiquette`` are both
   ``bounce``; otherwise record only and deliver;
6. ``conforms`` → deliver.

Rows 1 and 2 do not depend on the call preconditions (msg-12901). The table is split in two so
that rows 1-3 are decided before any inference: :func:`precheck` returns ``None`` exactly when
the second stage may be called, and :func:`after_stage` decides rows 4-6 from its outcome.

Every row is pinned by ``tests/test_etiquette_table.py``.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from enum import StrEnum

from .etiquette_runner import StageOutcome
from .etiquette_verdict import EtiquetteVerdict

ETIQUETTE_MODES = ("off", "shadow", "bounce")

_HUMAN_TASK = re.compile(r"^HUMAN-TASK:", re.MULTILINE)
_RETRY = re.compile(r"^RETRY:", re.MULTILINE)
_UNSURE_GOAL = re.compile(r"^TIER-C:\s*unsure:goal\?", re.MULTILINE)


class EtiquetteAction(StrEnum):
    DELIVER = "deliver"
    BOUNCE = "bounce"


@dataclass(frozen=True)
class EtiquetteDisposition:
    """One table row's result. ``called`` says whether the second stage was (to be) called."""

    row: int
    action: EtiquetteAction
    called: bool
    reason: str = ""
    retry: bool = False


def _deliver(row: int, reason: str, *, called: bool, retry: bool = False) -> EtiquetteDisposition:
    return EtiquetteDisposition(row, EtiquetteAction.DELIVER, called, reason, retry)


def precheck(
    *,
    first_stage_confirmed_to_human: bool,
    head: str,
    etiquette_mode: str,
    canonical_available: bool,
    halted: bool,
    tier_usable: bool,
) -> EtiquetteDisposition | None:
    """Rows 1-3. ``None`` means the second stage may be called; anything else is final."""
    if not first_stage_confirmed_to_human:
        return _deliver(1, "first_stage_not_confirmed_delivery", called=False)
    if _RETRY.search(head):
        return _deliver(2, "retry", called=False, retry=True)
    if _HUMAN_TASK.search(head):
        return _deliver(2, "human_task", called=False)
    if _UNSURE_GOAL.search(head):
        return _deliver(2, "unsure_goal", called=False)
    if etiquette_mode not in ("shadow", "bounce"):
        return _deliver(3, "etiquette_off", called=False)
    if not canonical_available:
        return _deliver(3, "canonical_unavailable", called=False)
    if halted:
        return _deliver(3, "halted", called=False)
    if not tier_usable:
        return _deliver(3, "tier_unusable", called=False)
    return None


def after_stage(
    outcome: StageOutcome, *, tierc_mode: str, etiquette_mode: str
) -> EtiquetteDisposition:
    """Rows 4-6, from the outcome of a stage :func:`precheck` let run."""
    if outcome.deadline_passed:
        return _deliver(4, "deadline", called=True)
    if outcome.error:
        return _deliver(4, f"error:{outcome.error}", called=True)
    if outcome.backend is None or not outcome.backend.accepted:
        return _deliver(4, "backend", called=True)
    if not outcome.usable or outcome.reply is None:
        return _deliver(4, "unusable", called=True)
    verdict = outcome.reply.verdict
    if verdict is EtiquetteVerdict.UNJUDGEABLE:
        return _deliver(4, f"unjudgeable:{outcome.reply.reason}", called=True)
    if verdict is EtiquetteVerdict.VIOLATES:
        if tierc_mode == "bounce" and etiquette_mode == "bounce":
            return EtiquetteDisposition(5, EtiquetteAction.BOUNCE, True, "violates")
        return _deliver(5, "violates_record_only", called=True)
    return _deliver(6, "conforms", called=True)


__all__ = [
    "ETIQUETTE_MODES",
    "EtiquetteAction",
    "EtiquetteDisposition",
    "after_stage",
    "precheck",
]
