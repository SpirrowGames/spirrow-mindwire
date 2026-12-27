"""Remote-dispatch ledger ``<state_dir>/remote-dispatch-ledger.json`` (ADR-2026-10-09-23, 4c-3b).

Written FIRST, before the inflight row (``transport=remote``) and before the turn request is
sent (order: ledger -> inflight -> request; thread msg-12681 §3a / msg-12689). Each entry names
one remote dispatch the Conductor has started and not yet recovered.

* Saved atomically (temp file + ``os.replace``). A failed save raises, and the caller must not
  send the request. Pinned by
  ``tests/test_executor_remote_dispatch_ledger.py::test_failed_save_leaves_previous_file``.
* Never deleted automatically: :meth:`RemoteDispatchLedger.remove` drops one entry and rewrites
  the file; nothing in this module unlinks it.
* A missing file is the empty ledger. An unreadable file (bad JSON, wrong version, wrong shape)
  raises :class:`RemoteLedgerUnreadableError`; so does a JSON object with a duplicate member,
  which the caller maps to the stop reason
  ``remote-ledger-unreadable``. Pinned by
  ``tests/test_executor_remote_dispatch_ledger.py::test_unreadable_ledger_raises``.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

from .inflight_lock import inflight_lock, unique_tmp

LEDGER_FILENAME = "remote-dispatch-ledger.json"
LEDGER_VERSION = 1
STOP_REASON_UNREADABLE = "remote-ledger-unreadable"


class RemoteLedgerUnreadableError(Exception):
    """The ledger exists but cannot be read; the Conductor must not start."""


@dataclass(frozen=True)
class RemoteDispatch:
    run_id: str
    executor: str
    thread_id: str
    request_id: str | None = None
    # The dispatch's project, so recovery can match the inflight row's full ``project/thread`` key
    # (PR #761 gate round 5, objection 2). ``None`` (an entry written before this field) is never
    # recovered automatically. Pinned by
    # ``tests/test_executor_recover_rows.py::test_row_of_another_project_is_kept``.
    project: str | None = None


def _entry(raw: object) -> RemoteDispatch:
    if not isinstance(raw, dict):
        raise RemoteLedgerUnreadableError("entry is not an object")
    for key in ("run_id", "executor", "thread_id"):
        if not isinstance(raw.get(key), str) or not raw[key]:
            raise RemoteLedgerUnreadableError(f"entry field {key!r} is missing or not a string")
    req = raw.get("request_id")
    if req is not None and not isinstance(req, str):
        raise RemoteLedgerUnreadableError("entry field 'request_id' is not a string")
    project = raw.get("project")
    if project is not None and (not isinstance(project, str) or not project):
        raise RemoteLedgerUnreadableError("entry field 'project' is not a non-empty string")
    extra = set(raw) - {"run_id", "executor", "thread_id", "request_id", "project"}
    if extra:
        raise RemoteLedgerUnreadableError(f"entry has unknown fields {sorted(extra)}")
    return RemoteDispatch(raw["run_id"], raw["executor"], raw["thread_id"], req, project)


def _no_duplicate_members(pairs: list[tuple[str, object]]) -> dict[str, object]:
    # Python's decoder keeps the last of duplicate members, which could hide an outstanding
    # dispatch behind a later empty ``dispatches`` (PR #761 gate round 5, objection 3). Pinned by
    # ``tests/test_executor_remote_dispatch_ledger.py::test_duplicate_members_are_unreadable``.
    out: dict[str, object] = {}
    for key, value in pairs:
        if key in out:
            raise ValueError(f"duplicate member {key!r}")
        out[key] = value
    return out


class RemoteDispatchLedger:
    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / LEDGER_FILENAME

    def load(self) -> list[RemoteDispatch]:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        except (OSError, UnicodeDecodeError) as exc:
            raise RemoteLedgerUnreadableError(f"{self.path}: {type(exc).__name__}") from exc
        try:
            data = json.loads(raw, object_pairs_hook=_no_duplicate_members)
        except (ValueError, RecursionError) as exc:
            raise RemoteLedgerUnreadableError(f"{self.path}: not JSON") from exc
        version = data.get("version") if isinstance(data, dict) else None
        if type(version) is not int or version != LEDGER_VERSION:
            raise RemoteLedgerUnreadableError(f"{self.path}: unsupported ledger (version != 1)")
        entries = data.get("dispatches")
        if not isinstance(entries, list):
            raise RemoteLedgerUnreadableError(f"{self.path}: 'dispatches' is not a list")
        out = [_entry(e) for e in entries]
        if len({d.run_id for d in out}) != len(out):
            raise RemoteLedgerUnreadableError(f"{self.path}: duplicate run_id")
        return out

    def _save(self, dispatches: list[RemoteDispatch]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {"version": LEDGER_VERSION, "dispatches": [asdict(d) for d in dispatches]}
        tmp = unique_tmp(self.path)
        try:
            tmp.write_text(json.dumps(body, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self.path)
        finally:
            # Only this writer's own temp file; after a successful replace it is gone already
            # (PR #776 gate round 1, objection 4).
            tmp.unlink(missing_ok=True)

    def add(self, dispatch: RemoteDispatch) -> None:
        """Record a dispatch before its inflight row and request, under the shared writer lock
        (PR #761 gate round 2 objection 5). Raises on any failure. Pinned by
        ``tests/test_executor_inflight_lock_core.py::test_concurrent_ledger_mutations_lose_nothing``."""
        with inflight_lock(self.path.parent):
            self.add_locked(dispatch)

    def remove(self, run_id: str) -> None:
        """Drop one recovered dispatch under the shared writer lock; the file itself is kept."""
        with inflight_lock(self.path.parent):
            self.remove_locked(run_id)

    def add_locked(self, dispatch: RemoteDispatch) -> None:
        """:meth:`add` for a caller that already holds :func:`.inflight_lock.inflight_lock`.

        The new entry is checked with the same rules :meth:`load` applies, so an add that succeeds
        never makes the next load fail; a bad entry raises ``ValueError`` and the file is left as
        it was (PR #776 gate round 1, objection 1). A string field holding a surrogate code point is
        refused too: JSON can write two different such strings the same way, so two run ids that
        differ here could read back as one (round 2, objection 1). Pinned by
        ``tests/test_executor_remote_dispatch_ledger.py::test_invalid_entry_is_refused_and_ledger_kept``
        and ``tests/test_executor_remote_dispatch_ledger.py::test_surrogate_field_is_refused``."""
        fields = asdict(dispatch)
        try:
            _entry(fields)
        except RemoteLedgerUnreadableError as exc:
            raise ValueError(f"invalid dispatch entry: {exc}") from exc
        for key, value in fields.items():
            if isinstance(value, str) and any(0xD800 <= ord(c) <= 0xDFFF for c in value):
                raise ValueError(f"invalid dispatch entry: field {key!r} has a surrogate")
        current = self.load()
        if any(d.run_id == dispatch.run_id for d in current):
            raise ValueError(f"run_id {dispatch.run_id!r} is already in the ledger")
        self._save([*current, dispatch])

    def remove_locked(self, run_id: str) -> None:
        """:meth:`remove` for a caller that already holds the lock (never auto-deletes the file)."""
        self._save([d for d in self.load() if d.run_id != run_id])
