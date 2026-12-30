"""Pre-claim classification of a Magickit turn-request row (ADR-2026-10-09-23 unit 4c-3c).

Design: Bohr msg-15107 Obj-3-2, go Einstein (the go that followed it). Not wired yet: nothing
calls :func:`classify_request_row` in 4c-3c; 4c-3d calls it before the claim, behind a
request-authenticity design. ``executor_tick_cli`` still refuses request mode.

The function is pure: it returns a verdict and writes no log (Einstein's structure advisory —
logging an ``ignore`` is the caller's job). The checks run in this fixed order and the first
that applies decides:

1. ``id`` is not a usable request id (not a string matching the request-id pattern
   ``request_http`` sends) → ``ignore``: there is no id to reject.
   ``tests/test_executor_request_classify.py::test_unusable_id_is_ignored``.
2. ``payload.role`` missing or other than ``implementer`` → ``reject("unsupported-role")``,
   whatever else the row lacks (``role = reviewer`` with no ``prompt`` included).
   ``tests/test_executor_request_classify.py::test_unsupported_role_wins_over_missing_fields``.
3. ``role = implementer`` but a required field is missing, of the wrong type, or empty — the
   fields :func:`~.request_http.turn_request_from_row` requires, plus ``payload.prompt`` as a
   non-empty string (msg-15105) → ``reject("malformed-request")``.
   ``tests/test_executor_request_classify.py::test_malformed_implementer_request_is_rejected``.
4. Otherwise ``take``, carrying the parsed :class:`~.executor_port.TurnRequest`.
   ``tests/test_executor_request_classify.py::test_well_formed_implementer_request_is_taken``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Literal

from .executor_port import TurnRequest
from .request_http import _REQUEST_ID, RequestPortError, turn_request_from_row

SUPPORTED_ROLE = "implementer"
REJECT_UNSUPPORTED_ROLE = "unsupported-role"
REJECT_MALFORMED = "malformed-request"


@dataclass(frozen=True)
class RowVerdict:
    """``action`` is ``take`` (``request_id`` and ``request`` set), ``reject``
    (``request_id`` and ``reason`` set) or ``ignore`` (nothing set)."""

    action: Literal["take", "reject", "ignore"]
    request_id: str | None = None
    reason: str | None = None
    request: TurnRequest | None = None


IGNORE = RowVerdict("ignore")


def classify_request_row(row: Any) -> RowVerdict:
    if not isinstance(row, Mapping):
        return IGNORE
    request_id = row.get("id")
    if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
        return IGNORE
    payload = row.get("payload")
    role = payload.get("role") if isinstance(payload, Mapping) else None
    if role != SUPPORTED_ROLE:
        return RowVerdict("reject", request_id=request_id, reason=REJECT_UNSUPPORTED_ROLE)
    assert isinstance(payload, Mapping)
    prompt = payload.get("prompt")
    if not isinstance(prompt, str) or not prompt:
        return RowVerdict("reject", request_id=request_id, reason=REJECT_MALFORMED)
    try:
        request = turn_request_from_row(row)
    except RequestPortError:
        return RowVerdict("reject", request_id=request_id, reason=REJECT_MALFORMED)
    return RowVerdict("take", request_id=request_id, request=request)
