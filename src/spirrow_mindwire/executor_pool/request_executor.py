"""Used-request store and request turn executor (ADR-2026-10-09-23 unit 4c-3d-2).

Design: Bohr msg-15879 / msg-15881 (4c-3d-2 scope), go Einstein (the message that followed
msg-15881), under Fermi's ruling msg-15777 (no request signing, no expiry). Not wired yet:
nothing in the Conductor or the executor tick calls :class:`UsedRequestStore` or
:class:`RequestTurnExecutor`; 4c-3d-3 does, and ``executor_tick_cli`` still refuses request mode.

:class:`UsedRequestStore` is a file of request ids that have already been used, one per line. It
has no signatures, no expiry and no pruning (msg-15777). The file is read on every check, so a
record survives a restart (``tests/test_executor_request_executor.py::
test_record_survives_restart``). :meth:`UsedRequestStore.check_and_record` answers:

- ``None`` — the id was not in the file and has now been appended (flushed and fsynced).
- ``request-already-used`` — the id is in the file; nothing is written
  (``tests/test_executor_request_executor.py::test_recorded_id_is_refused_again``).
- ``used-store-unavailable`` — the file is missing or could not be opened, read or written, or
  holds a record that is not a request id followed by a newline (a blank record, a non-id
  record, or an unterminated last record such as a torn append). This is never read as "not
  used yet" (``tests/test_executor_request_executor.py::test_unavailable_store_refuses``).

The store never creates its file (``tests/test_executor_request_executor.py::
test_unavailable_store_refuses[missing-file]``): the file must be provisioned, and made
durable, before the executor takes its first request, so that a crash cannot lose the newly
created directory entry and let a restarted executor start from an empty store. Who provisions
it is 4c-3d-3's wiring. The store takes no lock: one executor tick at a time is the caller's
job (the in-flight lock, 4c-3d-3). Records are streamed, so a check holds one record in memory
rather than the whole unpruned history.

:class:`RequestTurnExecutor` takes a ``take`` verdict from
:func:`~.request_classify.classify_request_row` and, in this order, the first refusal deciding:

1. :func:`~.request_classify.verify_request_binding` → its code
   (``binding-mismatch`` / ``identity-mismatch`` / ``project-not-served``);
2. :meth:`UsedRequestStore.check_and_record` → ``request-already-used`` /
   ``used-store-unavailable``;
3. the injected turn runner.

A refusal at 1 or 2 returns before the runner is called, and a binding refusal records nothing
in the store (``tests/test_executor_request_executor.py::test_binding_refusal_runs_nothing`` and
``::test_store_refusal_runs_nothing``). The id is recorded before the turn runs, so a turn that
crashes part-way is not run a second time for the same id
(``tests/test_executor_request_executor.py::test_crashed_turn_is_not_rerun``). Deriving the
local slot and clone is the injected runner's (for example
:class:`~.turn_runner.SlotTurnRunner`); this class does not choose one. What the Conductor does
with a refusal (park, release, reselect) is 4c-3d-3.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..value_objects import ChatroomEvent
from .executor_port import TurnRequest, TurnResult
from .request_classify import RowVerdict, verify_request_binding
from .request_http import REQUEST_ID

REFUSE_ALREADY_USED = "request-already-used"
REFUSE_STORE_UNAVAILABLE = "used-store-unavailable"


@dataclass(frozen=True)
class UsedRequestStore:
    path: Path

    def check_and_record(self, request_id: str) -> str | None:
        """``None`` when ``request_id`` was fresh and is now recorded, else the refusal code."""
        if not REQUEST_ID.fullmatch(request_id):
            raise ValueError(f"not a request id: {request_id!r}")
        try:
            # "r+b" never creates the file: a missing store is refused, not started empty.
            with open(self.path, "r+b") as fh:
                found = False
                for raw in fh:  # streamed: one record in memory at a time
                    if not raw.endswith(b"\n"):
                        return REFUSE_STORE_UNAVAILABLE  # unterminated (torn) last record
                    record = raw[:-1].decode("utf-8")
                    if not REQUEST_ID.fullmatch(record):
                        return REFUSE_STORE_UNAVAILABLE  # blank or non-id record
                    found = found or record == request_id
                if found:
                    return REFUSE_ALREADY_USED
                fh.seek(0, os.SEEK_END)
                fh.write(request_id.encode("utf-8") + b"\n")
                fh.flush()
                os.fsync(fh.fileno())
        except (OSError, UnicodeDecodeError):
            return REFUSE_STORE_UNAVAILABLE
        return None


TurnRunnerFn = Callable[[TurnRequest, ChatroomEvent], TurnResult]


@dataclass(frozen=True)
class ExecuteOutcome:
    """``status`` is ``ran`` (``result`` set) or ``refused`` (``reason`` set)."""

    status: Literal["ran", "refused"]
    request_id: str
    reason: str | None = None
    result: TurnResult | None = None


@dataclass(frozen=True)
class RequestTurnExecutor:
    executor: str
    identity: str
    projects: Collection[str]
    store: UsedRequestStore
    run_turn: TurnRunnerFn

    def execute(self, row: Mapping[str, Any], verdict: RowVerdict) -> ExecuteOutcome:
        if verdict.action != "take" or verdict.request is None or verdict.event is None:
            raise ValueError("RequestTurnExecutor.execute needs a 'take' verdict")
        request, event = verdict.request, verdict.event
        reason = verify_request_binding(
            row,
            request,
            event,
            executor=self.executor,
            identity=self.identity,
            projects=self.projects,
        )
        if reason is None:
            reason = self.store.check_and_record(request.request_id)
        if reason is not None:
            return ExecuteOutcome("refused", request.request_id, reason=reason)
        return ExecuteOutcome("ran", request.request_id, result=self.run_turn(request, event))


__all__ = [
    "REFUSE_ALREADY_USED",
    "REFUSE_STORE_UNAVAILABLE",
    "ExecuteOutcome",
    "RequestTurnExecutor",
    "UsedRequestStore",
]
