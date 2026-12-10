"""Which human stop a parked head is, for the decision material's ``human_stop``.

magickit's decision card drafts a reply from precedent ("判例による一次対応", magickit design
2026-12-09 §C). Two conductor stops both reach the card as ``stop_reason=human`` and need different
drafts:

- :attr:`HumanStop.ALREADY_REVIEWED` — the R6 note (``_post_already_reviewed_note``): this head
  already has a gate verdict, so the gate was not fired again. The human's usual reply is a hand
  re-nomination, ``NEXT: pr-review <ref>``; ``pr_ref`` carries ``<ref>`` exactly as the note's
  heading names it (the same string the note tells the human to write).
- :attr:`HumanStop.GUARD_I_REDIRECT` — the guard (i) redirect relay
  (``_format_guard_i_redirect_body``): a ``NEXT: <implementer>`` by a non-human author was held as
  a design→implement Tier-C gate.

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
``StopReason.HUMAN`` (or ``MERGE_WAIT``), which it maps to no value. The value is a hint for
drafting; nothing here changes how the conductor routes, and an absent value is how every head
was sent before this module.
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import StrEnum

from ..gate_admission import GateAdmission
from .gate_records import RELAY_AUTHOR, admission_heading_pr_ref, admission_line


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

    - ``already_reviewed``: posted by :data:`.gate_records.RELAY_AUTHOR`, first line the admission
      heading, and the ``ADMISSION:`` line under it says ``already_reviewed``. Every R6 note is
      one, including the merge-wait and advisory-promotion variants: the receiver reads
      ``parked_lane`` (``merge_wait``) beside it to tell those apart.
    - ``guard_i_redirect``: posted by :data:`.core.CONDUCTOR_RELAY_AUTHOR` with a first line that
      starts with :data:`.core.GUARD_I_REDIRECT_TITLE`.
    """
    if author == RELAY_AUTHOR:
        pr_ref = admission_heading_pr_ref(body)
        admission = admission_line(body)
        if (
            pr_ref is not None
            and admission is not None
            and admission[0] == GateAdmission.ALREADY_REVIEWED.value
        ):
            return HumanStopClassification(kind=HumanStop.ALREADY_REVIEWED, pr_ref=pr_ref)
        return HumanStopClassification()
    # Imported here, not at module top: ``core`` imports half the package, and this module is
    # read by the decision-request CLI, which needs nothing else from it.
    from .core import CONDUCTOR_RELAY_AUTHOR, GUARD_I_REDIRECT_TITLE

    if author == CONDUCTOR_RELAY_AUTHOR and _first_line(body).startswith(GUARD_I_REDIRECT_TITLE):
        return HumanStopClassification(kind=HumanStop.GUARD_I_REDIRECT)
    return HumanStopClassification()
