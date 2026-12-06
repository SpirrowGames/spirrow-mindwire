"""The PR gate's review outbox: an append-only JSONL record of the reviews the driver submitted.

Spec: T-gate-records-submitted-review-id — C as narrowed by msg-11042 (Obj-12-1: intent before
submit, ``unrecorded`` instead of a guessed id) and msg-11044 (Obj-13-1: a torn or malformed
outbox stops both submitting and appending; no repair), go'd in Einstein's go after msg-11044.

**Completeness is not authenticity.** A matched ``intent`` + ``submitted`` pair says only that
this outbox has no gap for that attempt. The file is unsigned and the driver runs as the same OS
user as the agents, so anyone with that user can write a well-formed pair. Until signing is
enabled (a separate, blocked step of this thread) nothing may treat this outbox as proof that the
gate submitted a review — magickit's ledger predicate in particular must not read it as a trust
root. There is deliberately no reader API here.

Record kinds (one JSON object per line, ``"v": 1``):

* ``intent``      — ``attempt_id``, ``pr`` (``owner/repo#n``), ``head_sha``, ``event``. Written,
  fsync'd, BEFORE the GitHub POST. No intent, no POST.
* ``submitted``   — ``attempt_id``, ``review_id`` (the ``id`` GitHub returned, a positive int).
* ``unrecorded``  — ``attempt_id``, ``pr``, ``head_sha``, ``reason``. The attempt may or may not
  have produced a review, and its id is not known. No id read back from GitHub is ever adopted.
* ``superseded``  — ``attempt_id``, ``by``: the attempt was replaced by a new one (the COMMENT
  fallback after a same-identity 422).

Every intent gets at most one of the other three (its *terminal* record). The only attempt the
record calls complete is an intent whose terminal record is ``submitted``.

Concurrency and torn writes: every :meth:`ReviewOutbox.session` takes an OS-level exclusive lock
on ``<outbox>.lock`` (an actual lock acquisition, not the file's existence) and holds it from the
validation of the whole file, through the POST, to the last append. Under that lock an intent with
no terminal record cannot belong to a live submit, so it is the trace of a run that stopped
between intent and terminal record.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..stall_ledger.lock import LedgerLock

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1

KIND_INTENT = "intent"
KIND_SUBMITTED = "submitted"
KIND_UNRECORDED = "unrecorded"
KIND_SUPERSEDED = "superseded"

#: The four record kinds. Any other ``kind`` makes the outbox corrupt.
RECORD_KINDS = (KIND_INTENT, KIND_SUBMITTED, KIND_UNRECORDED, KIND_SUPERSEDED)

_EVENTS = ("APPROVE", "REQUEST_CHANGES", "COMMENT")

#: Required string fields per kind (``v``, ``kind``, ``at`` are checked for every kind).
_STR_FIELDS: dict[str, tuple[str, ...]] = {
    KIND_INTENT: ("attempt_id", "pr", "head_sha", "event"),
    KIND_SUBMITTED: ("attempt_id",),
    KIND_UNRECORDED: ("attempt_id", "pr", "head_sha", "reason"),
    KIND_SUPERSEDED: ("attempt_id", "by"),
}

#: Default bound on waiting for the lock. Another conductor's gate holds it across its POST
#: (including the in-run retry sleeps, at most 2 x 60 s), so a bound shorter than that would
#: turn ordinary contention into an error.
DEFAULT_LOCK_TIMEOUT_S = 600.0
_LOCK_POLL_S = 0.5


class ReviewOutboxError(RuntimeError):
    """The outbox could not do its part, so the review was not (or not fully) recorded.

    Raised to end the run with an error. Raised before the POST, it means no POST happened.
    """


class ReviewOutboxCorruptError(ReviewOutboxError):
    """The outbox failed validation: nothing is appended and nothing is submitted until a person
    cleans the file up. No code here truncates, rewrites or repairs it."""


class ReviewOutboxLockedError(ReviewOutboxError):
    """The lock could not be acquired within the bound; nothing was read, written or submitted."""


class DanglingIntentError(ReviewOutboxError):
    """An earlier attempt for this PR head has an intent and no terminal record.

    It has now been marked ``unrecorded``. This run does not POST: that review may already be on
    GitHub, and re-posting to recover a record is exactly what the design forbids.
    """


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class _Intent:
    attempt_id: str
    pr: str
    head_sha: str


def validate_lines(data: bytes) -> dict[str, _Intent | None]:
    """Validate the whole outbox; return ``attempt_id -> intent`` for the OPEN attempts' map.

    The returned dict maps every attempt id to its :class:`_Intent` while the attempt is open
    (no terminal record yet) and to ``None`` once it is closed. Raises
    :class:`ReviewOutboxCorruptError` on: a last byte that is not ``\\n`` (a torn final line), a
    line that is not a JSON object, an unknown ``kind`` or schema version, a missing or
    mistyped field, a duplicate intent, a terminal record with no earlier intent, or a second
    terminal record for one attempt.
    """
    if not data:
        return {}
    if not data.endswith(b"\n"):
        raise ReviewOutboxCorruptError("outbox does not end with a newline (torn final line)")
    attempts: dict[str, _Intent | None] = {}
    for lineno, raw in enumerate(data.split(b"\n")[:-1], start=1):
        try:
            rec = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ReviewOutboxCorruptError(f"line {lineno}: not JSON ({exc})") from exc
        if not isinstance(rec, dict):
            raise ReviewOutboxCorruptError(f"line {lineno}: not a JSON object")
        kind = rec.get("kind")
        if kind not in RECORD_KINDS:
            raise ReviewOutboxCorruptError(f"line {lineno}: unknown kind {kind!r}")
        if rec.get("v") != SCHEMA_VERSION or not isinstance(rec.get("at"), str):
            raise ReviewOutboxCorruptError(f"line {lineno}: bad schema version or timestamp")
        for field in _STR_FIELDS[kind]:
            if not isinstance(rec.get(field), str):
                raise ReviewOutboxCorruptError(f"line {lineno}: {kind} lacks string {field!r}")
        attempt_id = rec["attempt_id"]
        if not attempt_id:
            raise ReviewOutboxCorruptError(f"line {lineno}: empty attempt_id")
        if kind == KIND_INTENT:
            if rec["event"] not in _EVENTS:
                raise ReviewOutboxCorruptError(f"line {lineno}: unknown event {rec['event']!r}")
            if attempt_id in attempts:
                raise ReviewOutboxCorruptError(f"line {lineno}: duplicate intent {attempt_id}")
            attempts[attempt_id] = _Intent(attempt_id, rec["pr"], rec["head_sha"])
            continue
        if kind == KIND_SUBMITTED:
            rid = rec.get("review_id")
            if not isinstance(rid, int) or isinstance(rid, bool) or rid <= 0:
                raise ReviewOutboxCorruptError(f"line {lineno}: submitted lacks a review_id")
        if kind == KIND_SUPERSEDED and rec["by"] == attempt_id:
            raise ReviewOutboxCorruptError(f"line {lineno}: attempt supersedes itself")
        if attempt_id not in attempts:
            raise ReviewOutboxCorruptError(f"line {lineno}: {kind} before any intent")
        if attempts[attempt_id] is None:
            raise ReviewOutboxCorruptError(f"line {lineno}: second terminal record")
        attempts[attempt_id] = None
    return attempts


class OutboxSession:
    """Appends to a validated outbox while the caller holds its lock. Build via
    :meth:`ReviewOutbox.session` only."""

    def __init__(self, path: Path, attempts: dict[str, _Intent | None]) -> None:
        self._path = path
        self._attempts = attempts

    def open_intents(self) -> list[_Intent]:
        return [i for i in self._attempts.values() if i is not None]

    def _append(self, record: dict[str, Any]) -> None:
        try:
            self._append_raw(record)
        except ReviewOutboxError:
            raise
        except OSError as exc:
            raise ReviewOutboxError(f"cannot append to review outbox {self._path}: {exc}") from exc

    def _append_raw(self, record: dict[str, Any]) -> None:
        line = json.dumps(record, ensure_ascii=True, separators=(",", ":")).encode("ascii") + b"\n"
        fd = os.open(self._path, os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0))
        try:
            # Re-check the tail immediately before every append: a file torn behind our back
            # (pinned by test_append_refuses_after_file_torn_mid_session) is never written on.
            size = os.fstat(fd).st_size
            if size:
                os.lseek(fd, size - 1, os.SEEK_SET)
                if os.read(fd, 1) != b"\n":
                    raise ReviewOutboxCorruptError("outbox tail is not a newline; refusing append")
            written = os.write(fd, line)
            if written != len(line):
                raise ReviewOutboxError(f"short write to outbox ({written}/{len(line)} bytes)")
            os.fsync(fd)
        finally:
            os.close(fd)

    @staticmethod
    def intent_id() -> str:
        """A fresh attempt id (for a ``superseded`` record written before its intent)."""
        return uuid.uuid4().hex

    def intent(self, *, pr: str, head_sha: str, event: str, attempt_id: str | None = None) -> str:
        attempt_id = attempt_id or self.intent_id()
        if attempt_id in self._attempts:
            raise ReviewOutboxError(f"attempt id {attempt_id} already used")
        self._append(
            {
                "v": SCHEMA_VERSION,
                "kind": KIND_INTENT,
                "attempt_id": attempt_id,
                "pr": pr,
                "head_sha": head_sha,
                "event": event,
                "at": _now(),
            }
        )
        self._attempts[attempt_id] = _Intent(attempt_id, pr, head_sha)
        return attempt_id

    def _close(self, attempt_id: str, record: dict[str, Any]) -> None:
        if self._attempts.get(attempt_id) is None:
            raise ReviewOutboxError(f"attempt {attempt_id} is not open")
        self._append({"v": SCHEMA_VERSION, "attempt_id": attempt_id, **record, "at": _now()})
        self._attempts[attempt_id] = None

    def submitted(self, attempt_id: str, *, review_id: int) -> None:
        self._close(attempt_id, {"kind": KIND_SUBMITTED, "review_id": review_id})

    def unrecorded(self, attempt_id: str, *, reason: str) -> None:
        intent = self._attempts.get(attempt_id)
        if intent is None:
            raise ReviewOutboxError(f"attempt {attempt_id} is not open")
        self._close(
            attempt_id,
            {
                "kind": KIND_UNRECORDED,
                "pr": intent.pr,
                "head_sha": intent.head_sha,
                "reason": reason,
            },
        )

    def superseded(self, attempt_id: str, *, by: str) -> None:
        self._close(attempt_id, {"kind": KIND_SUPERSEDED, "by": by})


class ReviewOutbox:
    """The outbox file plus its lock. See the module docstring for the record format."""

    def __init__(
        self,
        path: Path,
        *,
        lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self._lock_timeout_s = lock_timeout_s
        self._sleep = sleep
        self._monotonic = monotonic
        self._corrupt_logged = False

    async def _acquire(self) -> LedgerLock:
        lock = LedgerLock(self.lock_path)
        deadline = self._monotonic() + self._lock_timeout_s
        payload = {"pid": os.getpid(), "started_at": _now()}
        while not lock.acquire(payload):
            if self._monotonic() >= deadline:
                raise ReviewOutboxLockedError(
                    f"review outbox lock {self.lock_path} still held after "
                    f"{self._lock_timeout_s:.0f}s; not submitting"
                )
            await self._sleep(_LOCK_POLL_S)
        return lock

    @asynccontextmanager
    async def session(self) -> AsyncIterator[OutboxSession]:
        """Lock, validate the whole file, yield a session; release the lock on exit.

        Raises :class:`ReviewOutboxLockedError` / :class:`ReviewOutboxCorruptError` before
        yielding — the caller's POST lives inside the ``async with``, so it never runs then
        (pinned by test_locked_outbox_blocks_submit and test_corrupt_outbox_blocks_submit).
        """
        lock = await self._acquire()
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                data = self.path.read_bytes()
            except FileNotFoundError:
                data = b""
            except OSError as exc:
                raise ReviewOutboxError(f"cannot read review outbox {self.path}: {exc}") from exc
            try:
                attempts = validate_lines(data)
            except ReviewOutboxCorruptError as exc:
                if not self._corrupt_logged:
                    self._corrupt_logged = True
                    logger.error(
                        "review outbox %s is corrupt (%s): the PR gate submits nothing and "
                        "appends nothing until a person cleans the file up",
                        self.path,
                        exc,
                    )
                raise
            yield OutboxSession(self.path, attempts)
        finally:
            lock.release({"released_at": _now()})
