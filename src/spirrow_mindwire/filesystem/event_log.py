"""Append-only JSONL writer for thread event logs.

``logs/threads/<ULID>.jsonl`` — see ``docs/architecture.md`` §3.3. Each
line is one serialized :data:`spirrow_mindwire.schema.Event`.

Concurrency contract:
- ``append()`` holds the log's side lock (:func:`~spirrow_mindwire.filesystem.file_lock.held_lock`,
  ``<name>.lock``) for the write. The path carries no project, and from ADR-23 unit 5 several
  conductors run at once, so two processes may append to one log (PR-A0 A0b, Obj-13-4). A lock
  not taken within :data:`~spirrow_mindwire.filesystem.file_lock.APPEND_LOCK_WAIT_S` raises an
  ``OSError`` and nothing is written.

Atomicity & durability:
- ``append()`` does one binary ``write()`` of ``payload + b"\\n"``,
  preserving the "single ``write(2)`` ≤ PIPE_BUF (=4096) is atomic"
  property on local POSIX filesystems described in
  ``docs/logging-design.md``. NFS / network filesystems can split a
  single ``write()`` and need separate locking.
- Asymmetric with :func:`atomic_write_text`: the event log is a
  *best-effort* audit trail (an unclean shutdown may lose the last few
  appends), while message and meta.yaml writes go through
  ``atomic_write_text`` and fsync because their loss would corrupt the
  thread's authoritative state. The asymmetry is intentional.
- Multi-process / multi-host hardening (lock files, fsync per write,
  log rotation) is deferred to Phase 1+ where the cost-benefit flips.
"""

from __future__ import annotations

from pathlib import Path

from pydantic import TypeAdapter

from spirrow_mindwire.filesystem.file_lock import APPEND_LOCK_WAIT_S, held_lock
from spirrow_mindwire.schema import Event

_EVENT_ADAPTER: TypeAdapter[Event] = TypeAdapter(Event)


class EventLogWriter:
    """Append :data:`Event` instances to a thread's JSONL log.

    See module docstring for the concurrency / durability contract.
    Briefly: a side lock around each append; one binary
    ``write()`` per event; best-effort durability (no fsync).
    """

    def __init__(self, log_path: Path) -> None:
        self._log_path = log_path

    @property
    def log_path(self) -> Path:
        return self._log_path

    def append(self, event: Event) -> None:
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        payload = _EVENT_ADAPTER.dump_json(event, by_alias=True) + b"\n"
        # Binary append keeps each event a single low-level write,
        # preserving the "<4KB write(2) is atomic" property described in
        # docs/logging-design.md and avoiding an encode/decode round
        # trip.
        # The path carries no project, so two conductors may share it (PR-A0 A0b, Obj-13-4).
        with held_lock(self._log_path, APPEND_LOCK_WAIT_S), open(self._log_path, "ab") as f:
            f.write(payload)


__all__ = ["EventLogWriter"]
