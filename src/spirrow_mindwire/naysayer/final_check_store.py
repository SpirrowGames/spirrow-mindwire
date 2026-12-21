"""The final check's file I/O: the per-PR lock and the sidecar (T-pr-gate-cap-final-closure-check).

Design v5 §1 and v6 §3:

* **Per-PR lock** ``<outbox>.fc.<owner>__<repo>__<n>.lock``, an OS lock (the same
  :class:`~spirrow_mindwire.stall_ledger.lock.LedgerLock` the outbox uses), held for the whole
  final check of one PR — claim, model call, result, post. One PR's final check never waits on
  another's.
* **Sidecar** ``<outbox>.final_check.jsonl``, read and appended only while holding the existing
  outbox lock (:meth:`ReviewOutbox.locked`), briefly, never across the model call.
* **Lock order** is always per-PR lock → outbox lock. :meth:`FinalCheckStore.pr_lock` refuses
  to start while this store holds the outbox lock (pinned by
  tests/test_final_check_store.py::test_pr_lock_refused_inside_outbox_lock).

The sidecar and the outbox are kept, moved and backed up as one unit. What is lost when the
sidecar alone is lost: any record whose matching final-check marker is not yet on GitHub — the
latest result, or a later switch to the human (v6 §4, v7 §2).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from ..stall_ledger.lock import LedgerLock
from .final_check import (
    SIDECAR_SUFFIX,
    SidecarCorruptError,
    SidecarState,
    parse_sidecar,
    sidecar_line,
)
from .review_outbox import ReviewOutbox, validate_lines

_POLL_S = 0.5
_SAFE = re.compile(r"[^A-Za-z0-9._-]")


class FinalCheckLockedError(RuntimeError):
    """The per-PR lock was not acquired within the bound; nothing was read, written or posted."""


def pr_lock_name(pr: str) -> str:
    """``owner/repo#n`` → ``owner__repo__n`` (anything else unsafe becomes ``_``)."""
    owner_repo, _, number = pr.partition("#")
    owner, _, repo = owner_repo.partition("/")
    return "__".join(_SAFE.sub("_", part) for part in (owner, repo, number))


class FinalCheckStore:
    def __init__(
        self,
        outbox: ReviewOutbox,
        *,
        pr_lock_timeout_s: float,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self.outbox = outbox
        self.sidecar_path = outbox.path.with_name(outbox.path.name + SIDECAR_SUFFIX)
        self._pr_lock_timeout_s = pr_lock_timeout_s
        self._sleep = sleep
        self._monotonic = monotonic
        self._outbox_held = False
        #: Acquisition order, for the lock-order test: ("pr", name) / ("outbox", None).
        self.acquired: list[tuple[str, str | None]] = []

    def pr_lock_path(self, pr: str) -> Path:
        return self.outbox.path.with_name(f"{self.outbox.path.name}.fc.{pr_lock_name(pr)}.lock")

    @asynccontextmanager
    async def pr_lock(self, pr: str) -> AsyncIterator[None]:
        if self._outbox_held:
            raise RuntimeError("lock order: the per-PR lock is taken before the outbox lock")
        lock = LedgerLock(self.pr_lock_path(pr))
        deadline = self._monotonic() + self._pr_lock_timeout_s
        payload = {"pid": os.getpid(), "pr": pr}
        while not lock.acquire(payload):
            if self._monotonic() >= deadline:
                raise FinalCheckLockedError(
                    f"final-check lock for {pr} still held after {self._pr_lock_timeout_s:.0f}s"
                )
            await self._sleep(_POLL_S)
        self.acquired.append(("pr", pr))
        try:
            yield
        finally:
            lock.release({"released": True})

    @asynccontextmanager
    async def _outbox_lock(self) -> AsyncIterator[None]:
        async with self.outbox.locked():
            self._outbox_held = True
            self.acquired.append(("outbox", None))
            try:
                yield
            finally:
                self._outbox_held = False

    def _read_unlocked(self) -> SidecarState:
        try:
            data = self.sidecar_path.read_bytes()
        except FileNotFoundError:
            data = b""
        except OSError as exc:
            raise SidecarCorruptError(f"cannot read {self.sidecar_path}: {exc}") from exc
        return parse_sidecar(data)

    async def read(self) -> SidecarState:
        """Validate and return the whole sidecar, under the outbox lock (v6 §3)."""
        async with self._outbox_lock():
            return self._read_unlocked()

    async def l_recorded(self, *, pr: str, head_sha: str, review_id: str | None) -> bool:
        """:func:`verdict_recorded` over the review outbox, validated and read under its lock."""
        async with self._outbox_lock():
            try:
                data = self.outbox.path.read_bytes()
            except FileNotFoundError:
                return False
            validate_lines(data)  # a corrupt outbox raises, as every other reader does
            return verdict_recorded(data, pr=pr, head_sha=head_sha, review_id=review_id)

    async def append(self, record: Mapping[str, Any]) -> SidecarState:
        """Append one record and fsync it, under the outbox lock.

        The whole file, with the new line, is validated first: a record the reader would refuse
        is never written, and a file that is already corrupt is never appended to (fail-closed).
        Returns the state including the new record.
        """
        line = sidecar_line(record)
        async with self._outbox_lock():
            try:
                data = self.sidecar_path.read_bytes()
            except FileNotFoundError:
                data = b""
            state = parse_sidecar(data + line)
            fd = os.open(
                self.sidecar_path,
                os.O_RDWR | os.O_CREAT | os.O_APPEND | getattr(os, "O_BINARY", 0),
            )
            try:
                written = os.write(fd, line)
                if written != len(line):
                    raise SidecarCorruptError(f"short write ({written}/{len(line)} bytes)")
                os.fsync(fd)
            finally:
                os.close(fd)
            return state


def verdict_recorded(data: bytes, *, pr: str, head_sha: str, review_id: str | None) -> bool:
    """True when the review outbox ``data`` (already validated by the caller) holds an intent for
    ``(pr, head_sha)`` with event APPROVE / REQUEST_CHANGES whose ``submitted`` carries
    ``review_id`` — i.e. the last verdict L went out through the wired outbox (v5 §4). A COMMENT
    on the same head, another review id, or no ``submitted`` is ``False``. Pinned by
    tests/test_final_check_store.py::test_verdict_recorded_*."""
    if review_id is None or not review_id.isdigit():
        return False
    want = int(review_id)
    intents: dict[str, tuple[str, str, str]] = {}
    for raw in data.split(b"\n"):
        if not raw.strip():
            continue
        rec = json.loads(raw.decode("utf-8"))
        kind, attempt = rec.get("kind"), rec.get("attempt_id")
        if kind == "intent":
            intents[attempt] = (rec.get("pr"), rec.get("head_sha"), rec.get("event"))
        elif (
            kind == "submitted"
            and rec.get("review_id") == want
            and intents.get(attempt)
            in ((pr, head_sha, "APPROVE"), (pr, head_sha, "REQUEST_CHANGES"))
        ):
            return True
    return False


__all__ = ["FinalCheckLockedError", "FinalCheckStore", "pr_lock_name", "verdict_recorded"]
