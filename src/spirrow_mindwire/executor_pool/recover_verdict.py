"""The stop decision of ``mindwire executor-recover`` (ADR-2026-10-09-23 unit 4c-3b, unit 3).

Thread msg-12681 §3a: when ``executor_recover`` is on, ``executor-recover`` treats any row or
``*`` marker left in ``state/conductor-inflight.json`` as a run in flight and returns ``10``; the
sweep then launches nothing that tick (``deploy/lib/ExecutorRecoverGate.ps1``). Rows left in
``state/remote-dispatch-ledger.json`` after recovery stop it the same way, and so does that ledger
being unreadable (msg-12689).

This module only *decides*, after recovery has run; it never writes either file. Recovery itself
(clearing a remote row whose request completed with ``completion_auth == "token"``) comes before
it. :func:`stop_verdict` returns exit 0 and no line when nothing is left, else exit 10 and one
output line ``stop-reason=<reason>`` with one of exactly the four reasons the sweep reads.

The order of the checks is: the ``*`` marker, then the inflight rows, then the remote ledger.
Every way the inflight file can be unreadable maps to a stop, never to "nothing in flight":

* missing file → ``marker-absent`` (the sweep writes the ``absent`` marker into a missing file, so
  a missing file here means no marker has been written yet; it is read the same way);
* a ``*`` row whose ``reason`` is ``absent`` → ``marker-absent``; any other ``*`` row, or a file
  that does not parse as an object of objects → ``marker-corrupt``;
* any other row → ``inflight-row``;
* remote ledger unreadable → ``remote-ledger-unreadable``; an entry in it → ``inflight-row``.

An ``inflight-row`` line carries only ``executor=<name> run_id=<id>``. A value is printed only if
it is made of the characters the sweep's parser accepts; anything else is printed as ``?``, so no
other string from the file reaches the sweep log. A local row has no executor field and prints
``executor=local``. All of this is pinned by ``tests/test_executor_recover_verdict.py``.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

from .remote_dispatch_ledger import (
    STOP_REASON_UNREADABLE,
    RemoteDispatchLedger,
    RemoteLedgerUnreadableError,
)

CONDUCTOR_INFLIGHT_FILENAME = "conductor-inflight.json"
EXIT_IN_FLIGHT = 10
STOP_REASONS = ("inflight-row", "marker-absent", "marker-corrupt", STOP_REASON_UNREADABLE)

_EXECUTOR_RE = re.compile(r"[A-Za-z0-9._-]+")
_RUN_ID_RE = re.compile(r"[A-Za-z0-9._:-]+")


@dataclass(frozen=True)
class RecoverVerdict:
    exit_code: int
    line: str | None = None


def _safe(value: object, pattern: re.Pattern[str]) -> str:
    if isinstance(value, str) and pattern.fullmatch(value):
        return value
    return "?"


def _row_line(executor: object, run_id: object) -> str:
    return (
        f"stop-reason=inflight-row executor={_safe(executor, _EXECUTOR_RE)}"
        f" run_id={_safe(run_id, _RUN_ID_RE)}"
    )


def _stop(reason: str) -> RecoverVerdict:
    return RecoverVerdict(EXIT_IN_FLIGHT, f"stop-reason={reason}")


def stop_verdict(state_dir: Path) -> RecoverVerdict:
    path = state_dir / CONDUCTOR_INFLIGHT_FILENAME
    if not path.is_file():
        return _stop("marker-absent")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return _stop("marker-corrupt")
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        return _stop("marker-corrupt")
    marker = data.get("*")
    if marker is not None:
        return _stop("marker-absent" if marker.get("reason") == "absent" else "marker-corrupt")
    for run_id, row in data.items():
        return RecoverVerdict(EXIT_IN_FLIGHT, _row_line(row.get("executor", "local"), run_id))
    try:
        remaining = RemoteDispatchLedger(state_dir).load()
    except RemoteLedgerUnreadableError:
        return _stop(STOP_REASON_UNREADABLE)
    if remaining:
        first = remaining[0]
        return RecoverVerdict(EXIT_IN_FLIGHT, _row_line(first.executor, first.run_id))
    return RecoverVerdict(0)
