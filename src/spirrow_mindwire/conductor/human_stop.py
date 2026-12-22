"""Which human stop a parked head is, for the decision material's ``human_stop``.

magickit's decision card drafts a reply from precedent ("判例による一次対応", magickit design
2026-12-09 §C). Two conductor stops both reach the card as ``stop_reason=human`` and need different
drafts:

- :attr:`HumanStop.ALREADY_REVIEWED` — the R6 note (``_post_already_reviewed_note``): this head
  already has a gate verdict, so the gate was not fired again. The human's usual reply is a hand
  re-nomination, ``NEXT: pr-review <ref>``; ``pr_ref`` carries ``<ref>`` exactly as the note's
  heading names it (the same string the note tells the human to write).
- :attr:`HumanStop.GUARD_I_REDIRECT` — the guard (i) redirect relay
  (``_format_guard_i_redirect_body``) addressed to the human: a ``NEXT: <implementer>`` by a
  non-human author was held as a design→implement Tier-C gate.

Only a post that actually ends ``NEXT: human`` is either: the R6 promotion note, the merge-wait
R6 note and a relay sent back to its author are not classified (:func:`classify_human_stop`).

magickit could only tell these apart by matching our prose, which we are free to respell. This
module reads them from the strings their writers own instead — the admission heading and
``ADMISSION:`` line (:func:`.gate_records.render_admission_heading` /
:func:`.gate_records.render_admission_line`) and :data:`.core.GUARD_I_REDIRECT_TITLE` — and the
reserved author each writer posts under. Author strings are not authenticated (the chatroom's
trust model); the author check only keeps a human or AI post that quotes a heading from reading as
one.

Not a ``mindwire:stop`` marker (:mod:`.stop_marker`): the board files a marked head in the stalled
lane, and these two are decisions. Not ``facts.stop_kind`` (:mod:`.stop_kind`) either: that
vocabulary names why a card is in the ``stalled`` column, and both stops here are
``StopReason.HUMAN``, which it maps to no value. The value is a hint for
drafting; nothing here changes how the conductor routes, and an absent value is how every head
was sent before this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..gate_admission import GateAdmission
from .gate_records import (
    RELAY_AUTHOR,
    admission_heading_pr_ref,
    admission_line,
    has_advisory_promoted_marker,
    is_merge_wait_relay,
)
from .handoff import HUMAN_TOKEN, parse_next_token


class HumanStop(StrEnum):
    """The conductor stop a parked head is, when it is one magickit drafts a reply for."""

    ALREADY_REVIEWED = "already_reviewed"
    GUARD_I_REDIRECT = "guard_i_redirect"


@dataclass(frozen=True)
class HumanStopClassification:
    """:func:`classify_human_stop`'s answer. ``kind`` is ``None`` for every other head."""

    kind: HumanStop | None = None
    #: The PR ref on the R6 note's heading, raw (as written). Only for ``ALREADY_REVIEWED``.
    pr_ref: str | None = None


def _first_line(body: str) -> str:
    stripped = body.strip()
    return stripped.splitlines()[0].strip() if stripped else ""


def classify_human_stop(author: str, body: str) -> HumanStopClassification:
    """Classify a parked head by its ``author`` and (pre-cap) ``body``.

    A kind is returned only when **every** condition holds (T-human-stop-classification-for-
    decision-material design v0.3 D2); a single miss is ``None``:

    - (ii) the post really stops on the human: the last ``NEXT:`` line, read by the conductor's
      own reader (:func:`.handoff.parse_next_token`), is the reserved routing word
      :data:`.handoff.HUMAN_TOKEN` (a routing word, not the ``human`` role). A guard (i) relay sent
      back to its author, or an R6 post that ends ``NEXT: <implementer>`` (``MERGE-SELF:``), is not
      a human stop, with or without its promotion marker.
    - ``already_reviewed``: (i) posted by :data:`.gate_records.RELAY_AUTHOR`; first line the
      admission heading, and the ``ADMISSION:`` line under it says ``already_reviewed``; and
      (iii) neither an advisory promotion note (:func:`.gate_records.has_advisory_promoted_marker`)
      nor a merge-wait post (:func:`.gate_records.is_merge_wait_relay`). A merge wait is not a
      Tier-C decision, and the card's draft (``NEXT: pr-review <ref>``) would only park the same
      head in the merge wait again.
    - ``guard_i_redirect``: (i) posted by :data:`.core.CONDUCTOR_RELAY_AUTHOR` and (iv) a first
      line that starts with :data:`.core.GUARD_I_REDIRECT_TITLE`.

    Pinned row by row in ``tests/test_human_stop.py``.
    """
    token = parse_next_token(body)
    if token is None or token.casefold() != HUMAN_TOKEN:
        return HumanStopClassification()
    if author == RELAY_AUTHOR:
        pr_ref = admission_heading_pr_ref(body)
        admission = admission_line(body)
        if (
            pr_ref is not None
            and admission is not None
            and admission[0] == GateAdmission.ALREADY_REVIEWED.value
            and not has_advisory_promoted_marker(body)
            and not is_merge_wait_relay(body)
        ):
            return HumanStopClassification(kind=HumanStop.ALREADY_REVIEWED, pr_ref=pr_ref)
        return HumanStopClassification()
    # Imported here, not at module top: ``core`` imports half the package, and this module is
    # read by the decision-request CLI, which needs nothing else from it.
    from .core import CONDUCTOR_RELAY_AUTHOR, GUARD_I_REDIRECT_TITLE

    if author == CONDUCTOR_RELAY_AUTHOR and _first_line(body).startswith(GUARD_I_REDIRECT_TITLE):
        return HumanStopClassification(kind=HumanStop.GUARD_I_REDIRECT)
    return HumanStopClassification()
