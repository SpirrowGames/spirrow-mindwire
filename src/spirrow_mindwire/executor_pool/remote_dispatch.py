"""Dispatch order for a remote turn (ADR-2026-10-09-23 unit 4c-3b, msg-12681 §3a / msg-13744).

:func:`record_dispatch` writes, in this order, the ``state/remote-dispatch-ledger.json`` entry and
then the ``state/conductor-inflight.json`` row (``transport=remote``). It is passed to
:meth:`.remote.RemoteTurnDriver.start` as ``before_create``, so both are on disk before the turn
request is created; a failure in either raises and no request is sent.

An interruption after the ledger write, or after the inflight write, leaves a record that
:func:`.recover_verdict.stop_verdict` answers with ``10``, and a request that was never created
stays absent from Magickit, so the next tick starts nothing and sends nothing twice. Pinned by
``tests/test_executor_remote_dispatch.py::test_interrupt_after_ledger_sends_nothing_twice`` and
``tests/test_executor_remote_dispatch.py::test_interrupt_after_inflight_sends_nothing_twice``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .inflight_lock import inflight_lock, unique_tmp
from .recover_verdict import CONDUCTOR_INFLIGHT_FILENAME
from .remote_dispatch_ledger import RemoteDispatch, RemoteDispatchLedger


def _add_inflight_row(state_dir: Path, run_id: str, row: dict[str, Any]) -> None:
    path = state_dir / CONDUCTOR_INFLIGHT_FILENAME
    # A missing file is the verdict reader's ``marker-absent`` stop, not an empty store: refuse
    # rather than create it (PR-gate round 1, obj 6). Pinned by
    # ``tests/test_executor_remote_dispatch.py::test_missing_inflight_file_sends_no_request``.
    if not path.is_file():
        raise ValueError(f"{path}: inflight file is missing; not dispatching")
    loaded = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(loaded, dict) or not all(isinstance(v, dict) for v in loaded.values()):
        raise ValueError(f"{path}: not an object of objects")
    data: dict[str, Any] = loaded
    if "*" in data:
        raise ValueError(f"{path}: a '*' marker is present; not dispatching")
    if run_id in data:
        raise ValueError(f"{path}: run_id {run_id!r} already has a row")
    data[run_id] = row
    tmp = unique_tmp(path)
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def record_dispatch(
    state_dir: Path,
    *,
    run_id: str,
    project: str,
    thread_id: str,
    executor: str,
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> Callable[[str], None]:
    """Return the ``before_create`` hook that records ledger entry then inflight row."""

    def hook(request_id: str) -> None:
        # Both writes under the shared writer lock (objection 4; see .inflight_lock).
        with inflight_lock(state_dir):
            _record(request_id)

    def _record(request_id: str) -> None:
        RemoteDispatchLedger(state_dir).add_locked(
            RemoteDispatch(run_id, executor, thread_id, request_id)
        )
        _add_inflight_row(
            state_dir,
            run_id,
            {
                "project": project,
                "key": f"{project}/{thread_id}",
                "started_at": now().isoformat(),
                "executor": executor,
                "transport": "remote",
            },
        )

    return hook
