"""The decision-material PUT fields of an ``operator_work_to_human`` stop (PR-3, D-6).

Thread: T-discretion-precedents-inject-into-role-turns (Bohr msg-11551 D-6, rev.3 msg-11555
Obj-2-2, msg-11771 against magickit A-6, Einstein go msg-11983). Until this change a stop on
work by hand sent no material at all (T-next-operator-is-silent D4'), so the magickit card read
"no material" and the work was only visible by opening the thread. This module builds, without the
composer, the fields magickit's A-6 contract accepts for such a card:

* ``head_msg_id`` -- the head this module actually read (the I-16 rule: never ``last_msg_id``);
* ``parked_lane`` -- ``operator_work``;
* ``operator_task`` -- the text after the colon of the ``HUMAN-TASK:`` line, surrounding
  whitespace trimmed (:func:`spirrow_mindwire.conductor.parked_lane.classify_parked`). Sent in
  full: no truncation and no excerpt (rev.3 Obj-2-2, A-6 "never cut"). magickit refuses more than
  500 characters with a 400; the wrapper records that refusal from the actual response;
* the precedents keys copied from the head's own ``<!-- precedents: ... -->`` marker
  (:func:`spirrow_mindwire.precedents.marker_fields`), none of them when the head has no marker.

Everything here sits behind the ``MINDWIRE_MATERIAL_PUT_OPERATOR_WORK`` switch, which is off by
default; the sweep wrapper does not run this at all while it is off
(``tests/Test-DecisionComposerWiring.ps1``, check "PR-3 operator work: flag off: the material
script is not run").

**Reader of the payload.** The sweep wrapper, which forwards it to magickit's decision-material
PUT (read there by Takahito on the board). Nothing here posts to a chatroom thread, so no chatroom
fallback surface is involved.
"""

from __future__ import annotations

from typing import Any

from spirrow_mindwire.conductor.parked_lane import ParkedLane, classify_parked
from spirrow_mindwire.precedents import marker_fields, parse_precedents_marker

#: The decision-material keys carrying the head's precedents marker (rev.2 D-3). Shared by the
#: composer CLI (the decision lane) and this module (the operator-work lane).
PRECEDENTS_KEYS: tuple[str, ...] = (
    "precedents_state",
    "precedents_hash",
    "precedents_injected_hash",
)


def precedents_fields(head_body: str) -> dict[str, str]:
    """The precedents keys of ``head_body``'s own marker, as strings; ``{}`` without a marker.

    Pinned by ``tests/test_operator_work_material.py::test_precedents_fields_absent_without_marker``
    and ``::test_precedents_fields_copy_an_ok_marker``.
    """
    fields: dict[str, Any] = marker_fields(parse_precedents_marker(head_body))
    return {k: str(v) for k, v in fields.items() if k in PRECEDENTS_KEYS and v is not None}


def build_operator_work_material(head_msg_id: str, head_body: str) -> dict[str, Any]:
    """The material fields for the head ``head_msg_id`` whose pre-cap body is ``head_body``.

    Returns ``{"material": {...}}`` when the head is an operator-work park, otherwise
    ``{"material": None, "skip": "<why>"}``: the head may have moved since the conductor stopped,
    and a material describing a different head than the one the stop was about must not be sent.
    """
    if not head_msg_id:
        return {"material": None, "skip": "no_head"}
    result = classify_parked(head_body)
    if result.lane is not ParkedLane.OPERATOR_WORK:
        return {"material": None, "skip": f"lane={result.lane.value}"}
    if not result.operator_task:
        return {"material": None, "skip": "no_operator_task"}
    material: dict[str, Any] = {
        "head_msg_id": head_msg_id,
        "parked_lane": ParkedLane.OPERATOR_WORK.value,
        "operator_task": result.operator_task,
    }
    material.update(precedents_fields(head_body))
    return {"material": material}


__all__ = ["PRECEDENTS_KEYS", "build_operator_work_material", "precedents_fields"]
