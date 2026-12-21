"""Turn class of a sweep LAUNCH candidate: ``short`` or ``normal``.

T-role-lane-starves-under-one-launch-per-tick.

Design: Bohr msg-12268 §1 (target), msg-12270 §1 (state and transitions), msg-12272 §1
(guarantee range); Einstein approved it in the reply to msg-12272.

The sweep runs at most one worked role turn per tick, and a MERGE-SELF turn (merge a reviewed PR
into develop: minutes) used to wait in the same queue as a 10-37 minute implementation turn. The
class lets the sweep's role lane alternate between the two (``deploy/lib/SweepFairness.ps1``,
``Get-OrderedSweepCandidates``). It changes the ORDER of the role lane and nothing else: the
admission rule, the gate-before-role invariant, the post-run ``break`` and the conductor's own
routing (which re-reads the head at launch) are untouched.

The set is closed and has one member. ``short`` iff all of:

* the verdict is LAUNCH;
* the head carries the column-zero ``MERGE-SELF:`` line
  (:func:`~.gate_records.is_merge_self_relay`), read off the fetched body, or — on a head-cache
  hit, where no body is fetched — the ``last_observed_merge_self`` the same head left in the
  head_skip record;
* the NEXT token is a persona: not empty, not ``pr-review``, not a stop token. A MERGE-SELF relay
  names the implementer by construction (``conductor/core.py`` and ``orchestrator.py`` write the
  line directly above ``NEXT: <implementer>``), and decide reads no roster, so "names a persona"
  is the check this module can make.

Everything else is ``normal``: a relay without the mark, a MERGE-WAIT relay, a ``pr-review`` or
Summon head, a head that could not be read, and any exception while classifying. ``normal`` is the
side that leaves the order as it was.

Trust: :func:`~.gate_records.is_merge_self_relay` does not check the author. A forged line can only
move one candidate earlier in the role lane; it grants no permission and routes nothing.
"""

from __future__ import annotations

from typing import Literal

from spirrow_mindwire.conductor.gate_records import is_merge_self_relay
from spirrow_mindwire.conductor.handoff import PR_REVIEW_TOKEN
from spirrow_mindwire.conductor.head_skip import STOP_TOKENS, Decision

TurnClass = Literal["short", "normal"]

SHORT: TurnClass = "short"
NORMAL: TurnClass = "normal"


def head_is_merge_self(body: str) -> bool:
    """Does the head body carry the MERGE-SELF mark? Any error reads as ``False`` (``normal``).

    Pinned by tests/test_turn_class.py::test_head_is_merge_self_error_is_false.
    """
    try:
        return is_merge_self_relay(body)
    except Exception:  # the fail-safe side is "normal", whatever went wrong
        return False


def classify_turn(*, decision: Decision, token: str, merge_self: bool) -> TurnClass:
    """``short`` for a LAUNCH of a MERGE-SELF head naming a persona, else ``normal``.

    Pinned by tests/test_turn_class.py (positive and negative cases).
    """
    if decision is not Decision.LAUNCH or not merge_self:
        return NORMAL
    if not token or token == PR_REVIEW_TOKEN or token in STOP_TOKENS:
        return NORMAL
    return SHORT


__all__ = ["NORMAL", "SHORT", "TurnClass", "classify_turn", "head_is_merge_self"]
