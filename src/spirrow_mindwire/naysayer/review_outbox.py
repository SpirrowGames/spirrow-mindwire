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
* ``unrecorded``  — ``attempt_id``, ``pr``, ``head_sha``, ``reason``, ``outcome``. The review id
  is not known, and no id read back from GitHub is ever adopted. ``outcome`` says what is known
  about the POST: ``rejected`` — GitHub answered it with a 4xx, so no review was created;
  ``ambiguous`` — anything else (a lost response, a review that landed without a recorded id, a
  transport error, a 5xx, a cancelled or killed run). An ``ambiguous`` outcome makes its PR head
  *unresolved* for good: no later run POSTs for that ``pr`` + ``head_sha`` again, because that
  review may already be on GitHub (PR-gate #668 round 1, objection 1). Only a person clears it,
  by hand; a new push gives a new head and is not blocked.
* ``superseded``  — ``attempt_id``, ``by``: the attempt was replaced by a new one (the COMMENT
  fallback after a same-identity 422).

Every intent gets at most one of the other three (its *terminal* record). The only attempt the
record calls complete is an intent whose terminal record is ``submitted``. An open intent (no
terminal record) is also treated as unresolved for its head.

Durability of the file itself (PR-gate #668 round 1, objection 2): an ``fsync`` of the file does
not make its directory entry durable. Every session therefore, before it yields (so before any
POST), creates any missing directory below ``durable_root``, creates the file if absent, and
fsyncs the file and every directory from the file's parent up to ``durable_root`` inclusive.
``durable_root`` must already exist (it is provisioned, e.g. the daemon's data dir); if it does
not, or a sync fails, the session raises and nothing is POSTed.

Concurrency and torn writes: every :meth:`ReviewOutbox.session` takes an OS-level exclusive lock
on ``<outbox>.lock`` (an actual lock acquisition, not the file's existence) and holds it from the
validation of the whole file, through the POST, to the last append. Under that lock an intent with
no terminal record cannot belong to a live submit, so it is the trace of a run that stopped
between intent and terminal record.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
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
    KIND_UNRECORDED: ("attempt_id", "pr", "head_sha", "reason", "outcome"),
    KIND_SUPERSEDED: ("attempt_id", "by"),
}

OUTCOME_REJECTED = "rejected"
OUTCOME_AMBIGUOUS = "ambiguous"
#: What an ``unrecorded`` record knows about its POST (see the module docstring).
UNRECORDED_OUTCOMES = (OUTCOME_REJECTED, OUTCOME_AMBIGUOUS)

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


class UnresolvedOutcomeError(ReviewOutboxError):
    """An earlier attempt for this PR head ended with an unknown outcome (an ``ambiguous``
    ``unrecorded`` record, or an intent with no terminal record, now marked so).

    This run does not POST, and neither does any later one for that head: that review may
    already be on GitHub, and re-posting to recover a record is exactly what the design forbids.
    """


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class _Intent:
    attempt_id: str
    pr: str
    head_sha: str


@dataclass
class OutboxState:
    """What validation read: ``attempts`` maps every attempt id to its :class:`_Intent` while the
    attempt is open (no terminal record yet) and to ``None`` once it is closed; ``unresolved`` is
    the ``(pr, head_sha)`` set of every ``ambiguous`` ``unrecorded`` record."""

    attempts: dict[str, _Intent | None]
    unresolved: set[tuple[str, str]]


def validate_lines(data: bytes) -> OutboxState:
    """Validate the whole outbox and return its :class:`OutboxState`.

    Raises
    :class:`ReviewOutboxCorruptError` on: a last byte that is not ``\\n`` (a torn final line), a
    line that is not a JSON object, an unknown ``kind`` or schema version, a missing or
    mistyped field, a duplicate intent, a terminal record with no earlier intent, or a second
    terminal record for one attempt, an ``unrecorded`` with an unknown ``outcome`` or with a
    ``pr`` / ``head_sha`` other than its intent's.
    """
    attempts: dict[str, _Intent | None] = {}
    unresolved: set[tuple[str, str]] = set()
    if not data:
        return OutboxState(attempts, unresolved)
    if not data.endswith(b"\n"):
        raise ReviewOutboxCorruptError("outbox does not end with a newline (torn final line)")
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
        intent = attempts[attempt_id]
        if intent is None:
            raise ReviewOutboxCorruptError(f"line {lineno}: second terminal record")
        if kind == KIND_UNRECORDED:
            if rec["outcome"] not in UNRECORDED_OUTCOMES:
                raise ReviewOutboxCorruptError(f"line {lineno}: unknown outcome {rec['outcome']!r}")
            if (rec["pr"], rec["head_sha"]) != (intent.pr, intent.head_sha):
                raise ReviewOutboxCorruptError(f"line {lineno}: unrecorded does not match intent")
            if rec["outcome"] == OUTCOME_AMBIGUOUS:
                unresolved.add((intent.pr, intent.head_sha))
        attempts[attempt_id] = None
    return OutboxState(attempts, unresolved)


class OutboxSession:
    """Appends to a validated outbox while the caller holds its lock. Build via
    :meth:`ReviewOutbox.session` only."""

    def __init__(self, path: Path, state: OutboxState) -> None:
        self._path = path
        self._attempts = state.attempts
        self._unresolved = state.unresolved

    def open_intents(self) -> list[_Intent]:
        return [i for i in self._attempts.values() if i is not None]

    def is_unresolved(self, *, pr: str, head_sha: str) -> bool:
        """True when an earlier attempt for this head ended ambiguously, or is still open."""
        if (pr, head_sha) in self._unresolved:
            return True
        return any(i.pr == pr and i.head_sha == head_sha for i in self.open_intents())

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

    def unrecorded(self, attempt_id: str, *, reason: str, outcome: str) -> None:
        if outcome not in UNRECORDED_OUTCOMES:
            raise ValueError(f"unknown unrecorded outcome {outcome!r}")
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
                "outcome": outcome,
            },
        )
        if outcome == OUTCOME_AMBIGUOUS:
            self._unresolved.add((intent.pr, intent.head_sha))

    def superseded(self, attempt_id: str, *, by: str) -> None:
        self._close(attempt_id, {"kind": KIND_SUPERSEDED, "by": by})


class ReviewOutbox:
    """The outbox file plus its lock. See the module docstring for the record format."""

    def __init__(
        self,
        path: Path,
        *,
        durable_root: Path | None = None,
        lock_timeout_s: float = DEFAULT_LOCK_TIMEOUT_S,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.path = Path(path)
        self.lock_path = self.path.with_name(self.path.name + ".lock")
        self.durable_root = Path(durable_root) if durable_root is not None else self.path.parent
        if self.durable_root != self.path.parent and self.durable_root not in self.path.parents:
            raise ValueError(f"durable_root {self.durable_root} is not an ancestor of {self.path}")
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
        # Checked before the lock: acquiring it creates the lock file's missing parents.
        self._require_root()
        lock = await self._acquire()
        try:
            try:
                self._establish()
                data = self.path.read_bytes()
            except ReviewOutboxError:
                raise
            except OSError as exc:
                raise ReviewOutboxError(f"cannot read review outbox {self.path}: {exc}") from exc
            try:
                state = validate_lines(data)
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
            yield OutboxSession(self.path, state)
        finally:
            lock.release({"released_at": _now()})

    @asynccontextmanager
    async def locked(self) -> AsyncIterator[None]:
        """Hold only the outbox lock — no read, no validation of the outbox file.

        For the final check's sidecar (T-pr-gate-cap-final-closure-check v5 §1, v6 §3): its
        reads and appends happen under this same lock, briefly, so a PR's final check never
        holds it across the model call. Raises :class:`ReviewOutboxLockedError` when the
        bound passes, before yielding.
        """
        self._require_root()
        lock = await self._acquire()
        try:
            yield
        finally:
            lock.release({"released_at": _now()})

    def _require_root(self) -> None:
        if not self.durable_root.is_dir():
            raise ReviewOutboxError(
                f"review outbox root {self.durable_root} does not exist; not submitting"
            )

    def _establish(self) -> None:
        """Make the outbox file and its directory entries durable before anything is POSTed.

        Pinned by test_session_syncs_file_and_directories_before_post,
        test_missing_durable_root_blocks_submit and test_directory_sync_failure_blocks_submit.
        """
        self._require_root()
        chain = [self.path.parent, *self.path.parent.parents]
        chain = chain[: chain.index(self.durable_root) + 1]  # path.parent .. durable_root
        for directory in reversed(chain):
            with contextlib.suppress(FileExistsError):
                os.mkdir(directory)
        fd = os.open(self.path, os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
        for directory in chain:
            fsync_directory(directory)


def fsync_directory(path: Path) -> None:
    """Flush a directory so the entries in it (a new file, a new sub-directory) are durable.

    POSIX: ``fsync`` on the directory opened read-only. Windows: ``os.open`` cannot open a
    directory, so the handle comes from ``CreateFileW`` with ``FILE_FLAG_BACKUP_SEMANTICS`` and is
    passed to ``FlushFileBuffers``. Any failure raises :class:`ReviewOutboxError`.
    """
    if sys.platform == "win32":
        _fsync_directory_windows(path)
        return
    try:
        fd = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError as exc:
        raise ReviewOutboxError(f"cannot sync directory {path}: {exc}") from exc


def _fsync_directory_windows(path: Path) -> None:  # pragma: no cover - exercised on Windows only
    if sys.platform != "win32":  # keeps type checkers on other platforms off the Win32 API
        raise ReviewOutboxError("the Windows directory sync runs on Windows only")
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel32.CreateFileW
    create.restype = wintypes.HANDLE
    create.argtypes = [
        wintypes.LPCWSTR,
        wintypes.DWORD,
        wintypes.DWORD,
        ctypes.c_void_p,
        wintypes.DWORD,
        wintypes.DWORD,
        wintypes.HANDLE,
    ]
    kernel32.FlushFileBuffers.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    generic_write = 0x40000000
    share_all = 0x7
    open_existing = 3
    backup_semantics = 0x02000000
    invalid = wintypes.HANDLE(-1).value
    flags = backup_semantics
    handle = create(str(path), generic_write, share_all, None, open_existing, flags, None)
    if handle is None or handle == invalid:
        err = ctypes.get_last_error()
        raise ReviewOutboxError(f"cannot open directory {path} to sync it (winerror {err})")
    try:
        if not kernel32.FlushFileBuffers(handle):
            err = ctypes.get_last_error()
            raise ReviewOutboxError(f"cannot sync directory {path} (winerror {err})")
    finally:
        kernel32.CloseHandle(handle)
