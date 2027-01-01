"""Pre-claim classification of a Magickit turn-request row (ADR-2026-10-09-23 units 4c-3c, 4c-3d-1).

Design: Bohr msg-15107 Obj-3-2, go Einstein (the go that followed it); 4c-3d-1 replaces
``payload.prompt`` with ``payload.event`` (Bohr msg-15829 revision 8 D-b, under Fermi's ruling
msg-15777: no request signing). Not wired yet: nothing calls :func:`classify_request_row` or
:func:`verify_request_binding`; 4c-3d-3 calls them before the claim. ``executor_tick_cli`` still
refuses request mode.

The function is pure: it returns a verdict and writes no log (Einstein's structure advisory —
logging an ``ignore`` is the caller's job). The checks run in this fixed order and the first
that applies decides:

1. ``id`` is not a usable request id (not a string matching the request-id pattern
   ``request_http`` sends) → ``ignore``: there is no id to reject.
   ``tests/test_executor_request_classify.py::test_unusable_id_is_ignored``.
2. ``payload.role`` missing or other than ``implementer`` → ``reject("unsupported-role")``,
   whatever else the row lacks (``role = reviewer`` with no ``event`` included).
   ``tests/test_executor_request_classify.py::test_unsupported_role_wins_over_missing_fields``.
3. ``role = implementer`` but a required field is missing, of the wrong type, or empty — the
   fields :func:`~.request_http.turn_request_from_row` requires, plus ``payload.event`` that
   :func:`~.event_codec.decode_event` rebuilds (msg-15829 D-b) → ``reject("malformed-request")``.
   ``tests/test_executor_request_classify.py::test_malformed_implementer_request_is_rejected``.
4. Otherwise ``take``, carrying the parsed :class:`~.executor_port.TurnRequest` and the decoded
   :class:`~spirrow_mindwire.value_objects.ChatroomEvent`.
   ``tests/test_executor_request_classify.py::test_well_formed_implementer_request_is_taken``.

:func:`verify_request_binding` runs on a ``take`` and before the claim (msg-15829 D-c, ruling
msg-15777 item 1). It guards against accidents, not forgery: the row is unauthenticated. Pure as
well; the first check that fails decides:

1. row ``executor`` is not this executor's configured name → ``binding-mismatch``.
2. the event's ``thread_ref`` project or thread differs from the row's → ``binding-mismatch``.
3. ``payload.identity`` (the Conductor writes it at create: a queued row has no identity column,
   Magickit stores one only at claim — Einstein advisory 2 on revision 8) is not this executor's
   configured identity → ``identity-mismatch``.
4. row ``project`` is not in this executor's project list → ``project-not-served``. A bare
   string given as the list raises :class:`TypeError` before any check, so ``"playproof"`` never
   passes as a substring of ``"spirrow-playproof"``
   (``tests/test_executor_request_classify.py::test_string_project_list_is_refused``).

Pinned by ``tests/test_executor_request_classify.py::test_binding_mismatch_is_refused`` and
``::test_matching_binding_passes``.
"""

from __future__ import annotations

from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Any, Literal

from ..value_objects import ChatroomEvent
from .event_codec import EventCodecError, decode_event
from .executor_port import TurnRequest
from .request_http import REQUEST_ID, RequestPortError, turn_request_from_row

SUPPORTED_ROLE = "implementer"
REJECT_UNSUPPORTED_ROLE = "unsupported-role"
REJECT_MALFORMED = "malformed-request"
REJECT_BINDING_MISMATCH = "binding-mismatch"
REJECT_IDENTITY_MISMATCH = "identity-mismatch"
REJECT_PROJECT_NOT_SERVED = "project-not-served"


@dataclass(frozen=True)
class RowVerdict:
    """``action`` is ``take`` (``request_id`` and ``request`` set), ``reject``
    (``request_id`` and ``reason`` set) or ``ignore`` (nothing set)."""

    action: Literal["take", "reject", "ignore"]
    request_id: str | None = None
    reason: str | None = None
    request: TurnRequest | None = None
    event: ChatroomEvent | None = None


IGNORE = RowVerdict("ignore")


def classify_request_row(row: Any) -> RowVerdict:
    if not isinstance(row, Mapping):
        return IGNORE
    request_id = row.get("id")
    if not isinstance(request_id, str) or not REQUEST_ID.fullmatch(request_id):
        return IGNORE
    payload = row.get("payload")
    role = payload.get("role") if isinstance(payload, Mapping) else None
    if role != SUPPORTED_ROLE:
        return RowVerdict("reject", request_id=request_id, reason=REJECT_UNSUPPORTED_ROLE)
    assert isinstance(payload, Mapping)
    try:
        event = decode_event(payload.get("event"))
        request = turn_request_from_row(row)
    except (EventCodecError, RequestPortError):
        return RowVerdict("reject", request_id=request_id, reason=REJECT_MALFORMED)
    return RowVerdict("take", request_id=request_id, request=request, event=event)


def verify_request_binding(
    row: Mapping[str, Any],
    request: TurnRequest,
    event: ChatroomEvent,
    *,
    executor: str,
    identity: str,
    projects: Collection[str],
) -> str | None:
    """The reject reason for a taken row that is not meant for this executor, or ``None``."""
    if isinstance(projects, (str, bytes)):
        raise TypeError("projects must be a collection of project names, not a string")
    if row.get("executor") != executor:
        return REJECT_BINDING_MISMATCH
    if (event.thread_ref.project_id, event.thread_ref.thread_id) != (
        request.project,
        request.thread_id,
    ):
        return REJECT_BINDING_MISMATCH
    if request.payload.get("identity") != identity:
        return REJECT_IDENTITY_MISMATCH
    if request.project not in projects:
        return REJECT_PROJECT_NOT_SERVED
    return None
