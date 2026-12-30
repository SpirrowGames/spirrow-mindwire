"""Close a session-board row that has no claim record here, through Conclair's operator_end.

T-session-board-operator-end-cli, design v3 (Bohr msg-12832; Einstein's go answering it, after
rounds msg-12829 / msg-12831). This module is the INTERNAL half only (v2 Obj-1-3): the public
CLI does not reach it yet, and ``mindwire session-board-recover --without-claim-record`` still
refuses without ``--dry-run`` until the Magickit relay's tool contract is settled
(spirrow-magickit/T-magickit-session-operator-end-relay). The relay call is injected
(``relay_call``); the adapter that maps the relay tool's real answer onto :class:`RelayResponse`
lands with the public ``--close`` in the PR that adds the ``run_without_record`` dispatcher
(v3 Obj-2-3). :mod:`.session_board_without_record` stays read only.

What :func:`operator_end_row` does, in order:

1. Refuses a ``ruling`` that is not ``<project>/msg-<n>`` (its form only; whether the ruling is
   valid is not judged here). Nothing else runs.
2. Runs :func:`~.session_board_without_record.dry_run` in this same call (D-2). The evidence is
   never read from outside (no ``--evidence-file``).
3. ``would_close`` not true: refused, the relay is never called.
4. Otherwise sends ``{uuid, evidence, ruling, claimed_os_user}`` to the relay, ``evidence`` being
   the dry-run's report unmodified. No ``authenticated_principal``: the relay builds it from its
   own authenticated session (D-3).
5. Classifies the answer (D-4, v2 Obj-1-1 / Obj-1-2) and returns the exit code and the json
   line's payload, which carries the evidence and ruling sent and the status / ``error_type`` /
   ``details`` seen.

It never writes the claim store and never falls back to ``declare_end`` / ``SessionBoard.end``,
on any outcome. All of the above is pinned by tests/test_session_board_operator_end.py
(``test_evidence_not_holding_never_calls_the_relay``, ``test_sent_evidence_is_the_dry_run_report``,
``test_no_principal_is_sent``, ``test_classification_table``, ``test_404_needs_code_and_uuid``,
``test_bad_ruling_runs_nothing``, ``test_would_close_must_be_literal_true``,
``test_unserialisable_evidence_is_failed_without_relay``,
``test_dry_run_exception_is_failed_without_disclosure`` and
``test_no_outcome_writes_the_claim_store_or_declares_end``).
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .magickit.client import McpToolCaller
from .session_board_without_record import DryRunChecks, dry_run

OPERATOR_END_PREFIX = "MINDWIRE_SESSION_BOARD_OPERATOR_END "
#: Conclair's fixed code on operator_end's "no row" 404 (spirrow-conclair#49, msg-178 / msg-182).
SESSION_NOT_FOUND_CODE = "operator_end_session_not_found"

OUTCOME_CLOSED = "closed"
OUTCOME_ALREADY_ENDED = "already_ended"
OUTCOME_REFUSED = "refused"
OUTCOME_FAILED = "failed"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_REFUSED = 2

#: ``<project>/msg-<n>``: a lowercase project slug, then a message id.
_RULING_RE = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*/msg-[1-9][0-9]*")
#: Statuses whose answer is Conclair refusing the call, the code passed through (D-4).
_REFUSING_STATUSES = frozenset({403, 409, 422})


@dataclass(frozen=True)
class RelayResponse:
    """What the CLI needs back from the relay (the requirement on the relay thread, v2 Obj-1-1):
    Conclair's HTTP status, and for an error its ``error_type`` and ``details`` unprocessed.

    ``result`` / ``audit_id`` are for a 200 (``ended`` or ``already_ended``). How the relay
    tool's real answer maps onto these fields is not settled yet: the adapter that does it
    lands with the public ``--close``."""

    status: int
    result: str | None = None
    audit_id: str | None = None
    error_type: str | None = None
    details: Any = None


RelayCall = Callable[[dict[str, Any]], Awaitable[RelayResponse]]


def ruling_is_well_formed(ruling: str | None) -> bool:
    """``<project>/msg-<n>``, nothing else. Pinned by
    tests/test_session_board_operator_end.py::test_ruling_form."""
    return ruling is not None and _RULING_RE.fullmatch(ruling) is not None


def classify(response: RelayResponse, uuid: str) -> tuple[str, int, str]:
    """``(outcome, exit, detail)`` for the relay's answer to closing ``uuid`` (D-4).

    A 404 is a refusal ("no such row") only when ``details.code`` is
    :data:`SESSION_NOT_FOUND_CODE` and ``details.cc_session_uuid`` is ``uuid``; any other 404 is
    ``failed`` with no cause named (v2 Obj-1-1 / Obj-1-2). A 200 whose ``result`` is not
    ``ended`` / ``already_ended`` is ``failed``. Pinned by
    tests/test_session_board_operator_end.py::test_classification_table and
    ::test_404_needs_code_and_uuid."""
    status = response.status
    details = response.details if isinstance(response.details, Mapping) else {}
    code = details.get("code")
    if status == 200:
        if response.result == "ended":
            return OUTCOME_CLOSED, EXIT_OK, "operator_end ended the row"
        if response.result == "already_ended":
            return OUTCOME_ALREADY_ENDED, EXIT_OK, "the row was already ended"
        return OUTCOME_FAILED, EXIT_FAILED, f"200 with an unknown result {response.result!r}"
    if status == 404:
        if code == SESSION_NOT_FOUND_CODE and details.get("cc_session_uuid") == uuid:
            return OUTCOME_REFUSED, EXIT_REFUSED, "Conclair has no row with this uuid"
        return (
            OUTCOME_FAILED,
            EXIT_FAILED,
            "404 without matching session-not-found code and uuid: session absence not established",
        )
    if status in _REFUSING_STATUSES:
        named = code if isinstance(code, str) and code else response.error_type
        return OUTCOME_REFUSED, EXIT_REFUSED, f"Conclair refused ({status} {named})"
    return OUTCOME_FAILED, EXIT_FAILED, f"unexpected status {status}"


async def operator_end_row(
    mcp: McpToolCaller,
    *,
    project: str,
    uuid: str,
    state_dir: Path,
    checks: DryRunChecks,
    ruling: str | None,
    claimed_os_user: str,
    relay_call: RelayCall,
) -> tuple[int, dict[str, Any]]:
    """Dry-run ``uuid`` and, only if every piece of evidence holds, ask the relay to end it.

    Returns ``(exit, payload)``; the payload is the json line after :data:`OPERATOR_END_PREFIX`.
    Never raises: a dry-run or relay exception is ``failed`` (its type name only). See the
    module docstring for what it never does and the tests that pin it."""
    payload: dict[str, Any] = {
        "uuid": uuid,
        "project": project,
        "ruling": ruling,
        "claimed_os_user": claimed_os_user,
        "evidence": None,
        "relay_called": False,
        "status": None,
        "error_type": None,
        "details": None,
        "audit_id": None,
    }

    def done(outcome: str, code: int, detail: str) -> tuple[int, dict[str, Any]]:
        payload.update(outcome=outcome, exit=code, detail=detail)
        return code, payload

    if not ruling_is_well_formed(ruling):
        return done(OUTCOME_REFUSED, EXIT_REFUSED, "--ruling must be <project>/msg-<n>")
    try:
        report = await dry_run(mcp, project=project, uuid=uuid, state_dir=state_dir, checks=checks)
        # The record of what is sent, taken before the call (v3 Obj-2-1): NaN refuses here.
        sent = json.dumps(report, sort_keys=True, allow_nan=False)
    except Exception as exc:
        return done(OUTCOME_FAILED, EXIT_FAILED, f"dry-run failed: {type(exc).__name__}")
    payload["evidence"] = json.loads(sent)
    if report.get("would_close") is not True:
        return done(OUTCOME_REFUSED, EXIT_REFUSED, "the evidence does not hold: relay not called")
    arguments: dict[str, Any] = {
        "uuid": uuid,
        "evidence": report,
        "ruling": ruling,
        "claimed_os_user": claimed_os_user,
    }
    payload["relay_called"] = True
    try:
        response = await relay_call(arguments)
    except Exception as exc:
        return done(OUTCOME_FAILED, EXIT_FAILED, f"relay call failed: {type(exc).__name__}")
    payload.update(
        status=response.status,
        error_type=response.error_type,
        details=response.details,
        audit_id=response.audit_id,
    )
    return done(*classify(response, uuid))


__all__ = [
    "EXIT_FAILED",
    "EXIT_OK",
    "EXIT_REFUSED",
    "OPERATOR_END_PREFIX",
    "OUTCOME_ALREADY_ENDED",
    "OUTCOME_CLOSED",
    "OUTCOME_FAILED",
    "OUTCOME_REFUSED",
    "SESSION_NOT_FOUND_CODE",
    "RelayCall",
    "RelayResponse",
    "classify",
    "operator_end_row",
    "ruling_is_well_formed",
]
