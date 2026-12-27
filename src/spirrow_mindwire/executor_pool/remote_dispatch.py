"""Dispatch order for a remote turn (ADR-2026-10-09-23 unit 4c-3b, msg-12681 §3a / msg-13744).

:func:`record_dispatch` writes, in this order, the ``state/remote-dispatch-ledger.json`` entry
and then the ``state/conductor-inflight.json`` row (``transport=remote``).
:meth:`.remote.RemoteTurnDriver.start` builds and runs it itself before it saves or creates
anything (there is no caller-supplied hook), so both are on disk before the turn request is
created; a failure in either raises and no request is sent. A thread that still has an
outstanding record is refused, whatever the new run id.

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
    for other, existing in data.items():
        if existing.get("transport") == "remote" and existing.get("key") == row["key"]:
            raise ValueError(f"{path}: {row['key']} already has a remote row {other!r}")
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
    """Return the recorder :meth:`.remote.RemoteTurnDriver.start` calls with the minted request id:
    it writes the ledger entry, then the inflight row, under the shared writer lock."""

    def hook(request_id: str) -> None:
        # Both writes under the shared writer lock (objection 4; see .inflight_lock).
        with inflight_lock(state_dir):
            _record(request_id)

    def _record(request_id: str) -> None:
        # Retry exclusion (PR #761 gate round 3, objection 1): the run id is the freshly minted
        # request id, so a duplicate-run check alone would let a retry of an interrupted dispatch
        # through under a new id. Under the lock, refuse while the thread still has an outstanding
        # record of any run — a ledger entry, or a remote inflight row for its key. Pinned by
        # tests/test_executor_remote_dispatch.py::test_interrupt_after_ledger_sends_nothing_twice
        # and ::test_interrupt_after_inflight_sends_nothing_twice (both with distinct successive
        # request ids), and ::test_remote_row_for_the_thread_refuses_a_new_dispatch.
        ledger = RemoteDispatchLedger(state_dir)
        outstanding = [d.run_id for d in ledger.load() if d.thread_id == thread_id]
        if outstanding:
            raise ValueError(
                f"thread {thread_id!r} has an outstanding dispatch {outstanding[0]!r}; "
                "not dispatching"
            )
        # Row-only preflight (PR #761 gate round 4, objection 2): refuse a leftover remote row for
        # the key before the ledger entry is written, so a refusal leaves both files unchanged.
        # Pinned by tests/test_executor_remote_dispatch.py::
        # test_remote_row_for_the_thread_refuses_a_new_dispatch.
        key = f"{project}/{thread_id}"
        inflight = state_dir / CONDUCTOR_INFLIGHT_FILENAME
        if inflight.is_file():
            rows = json.loads(inflight.read_text(encoding="utf-8"))
            if isinstance(rows, dict):
                for other, existing in rows.items():
                    if (
                        isinstance(existing, dict)
                        and existing.get("transport") == "remote"
                        and existing.get("key") == key
                    ):
                        raise ValueError(f"{inflight}: {key} already has a remote row {other!r}")
        ledger.add_locked(RemoteDispatch(run_id, executor, thread_id, request_id))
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


def forget_dispatch(state_dir: Path, *, run_id: str, project: str, thread_id: str) -> None:
    """Drop the records :func:`record_dispatch` wrote for ``run_id`` when Magickit refused the
    create and wrote nothing (``executor_reserved``, ``request_id_mismatch``; PR #761 gate round 3,
    objection 1), so the thread is not held by a request that does not exist. Under the shared
    writer lock: the inflight row (only a remote row for this thread's key), then the ledger entry
    (only the one whose request id is ``run_id``); an interruption between the two leaves the
    ledger entry, which still stops launches. Pinned by
    ``tests/test_executor_remote.py::test_reserved_executor_clears_and_reselects`` and
    ``tests/test_executor_remote.py::test_request_id_mismatch_parks_and_never_withdraws``."""
    with inflight_lock(state_dir):
        path = state_dir / CONDUCTOR_INFLIGHT_FILENAME
        data = json.loads(path.read_text(encoding="utf-8"))
        row = data.get(run_id) if isinstance(data, dict) else None
        if (
            isinstance(row, dict)
            and row.get("transport") == "remote"
            and row.get("key") == f"{project}/{thread_id}"
        ):
            del data[run_id]
            tmp = unique_tmp(path)
            tmp.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, path)
        ledger = RemoteDispatchLedger(state_dir)
        if any(d.run_id == run_id and d.request_id == run_id for d in ledger.load()):
            ledger.remove_locked(run_id)
