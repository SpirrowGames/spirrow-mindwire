"""The recovery step of ``mindwire executor-recover`` (ADR-2026-10-09-23 unit 4c-3b, unit 1).

Runs before :func:`.recover_verdict.stop_verdict`. For each entry of
``state/remote-dispatch-ledger.json`` that carries a ``request_id``, it asks Magickit for the
request's row and, only when :func:`.remote.completed_with_claim_token` answers ``True``, clears
that run: first its row in ``state/conductor-inflight.json``, then its ledger entry (the reverse of
the dispatch order ledger → inflight → request, so an interruption between the two writes leaves
the ledger entry, which keeps the verdict at ``10`` and is recovered again on the next tick).

Everything else keeps the run, so the verdict stops launches (msg-13744: a failed read keeps the
row): an unreadable ledger or inflight file, an entry without ``request_id``, a status call that
raises or returns ``None``, a row that is not ``done`` with ``completion_auth == "token"``, and an
inflight row whose ``executor`` or full ``project/thread`` key differs from the ledger entry's, and
an entry that records no project. Pinned by
``tests/test_executor_recover_rows.py``.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from .inflight_lock import inflight_lock, unique_tmp
from .recover_verdict import CONDUCTOR_INFLIGHT_FILENAME
from .remote import TurnRequestClient, completed_with_claim_token
from .remote_dispatch_ledger import (
    RemoteDispatch,
    RemoteDispatchLedger,
    RemoteLedgerUnreadableError,
)


def _load_inflight(path: Path) -> dict[str, Any] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return None
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        return None
    return data


def row_owned_by(row: dict[str, object], dispatch: RemoteDispatch) -> bool:
    """``True`` only for the inflight row ``dispatch`` wrote.

    Same executor, remote transport, project and full ``project/thread`` key (PR-gate round 1
    obj 5, PR #761 round 5 obj 2, round 6 obj 2); a row with any of them missing or different is
    left for manual recovery. Pinned by ``tests/test_executor_recover_rows.py``
    ``::test_row_of_another_turn_is_kept``, ``::test_row_of_another_project_is_kept`` and
    ``::test_row_with_contradictory_project_is_kept``.
    """
    return (
        dispatch.project is not None
        and row.get("executor") == dispatch.executor
        and row.get("transport") == "remote"
        and row.get("project") == dispatch.project
        and row.get("key") == f"{dispatch.project}/{dispatch.thread_id}"
    )


def _drop_inflight_row(state_dir: Path, dispatch: RemoteDispatch) -> bool:
    """Remove ``dispatch``'s inflight row. ``True`` when the row is gone (already, or now)."""
    path = state_dir / CONDUCTOR_INFLIGHT_FILENAME
    if not path.is_file():
        return False
    data = _load_inflight(path)
    if data is None:
        return False
    # An entry with no recorded project is left for manual recovery, whether or not its inflight
    # row still exists (PR #761 gate round 5 obj 2, round 6 obj 1). Pinned by
    # ``tests/test_executor_recover_rows.py::test_entry_without_project_is_kept``.
    if dispatch.project is None:
        return False
    row = data.get(dispatch.run_id)
    if row is None:
        return True
    if not row_owned_by(row, dispatch):
        return False
    del data[dispatch.run_id]
    tmp = unique_tmp(path)
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)
    return True


async def recover_completed(state_dir: Path, client: TurnRequestClient) -> list[str]:
    """Clear every remote run whose request completed with the claim token; return their run ids."""
    ledger = RemoteDispatchLedger(state_dir)
    try:
        dispatches = ledger.load()
    except RemoteLedgerUnreadableError:
        return []
    recovered: list[str] = []
    for dispatch in dispatches:
        if dispatch.request_id is None:
            continue
        try:
            row = await client.status(dispatch.request_id)
        except Exception:  # any failed read keeps the run (fail-safe)
            continue
        if row is None or not completed_with_claim_token(row):
            continue
        # Both removals under the shared writer lock (objection 4); a lock timeout keeps the run.
        try:
            with inflight_lock(state_dir):
                # Re-read under the lock: the entry must still be exactly the dispatch whose
                # status was checked (request id included), or a replacement that reused the run
                # id is left alone (PR #761 gate round 2 objection 4). Pinned by
                # ``tests/test_executor_recover_rows.py::test_replacement_during_status_is_kept``.
                if dispatch not in ledger.load():
                    continue
                if not _drop_inflight_row(state_dir, dispatch):
                    continue
                ledger.remove_locked(dispatch.run_id)
        except (TimeoutError, RemoteLedgerUnreadableError):
            continue
        recovered.append(dispatch.run_id)
    return recovered
