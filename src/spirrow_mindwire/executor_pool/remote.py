"""The Conductor's side of a remote turn (ADR-2026-10-09-23 unit 4c; design v6, thread
T-adr23-unit4-remote-executors-voxel-dev-and-proof-dev).

One remote turn is one ``inflight_remote`` record, saved locally before every step that talks to
Magickit, and moved through::

    creating → sent → claimed → posting → posted → (record removed)

* ``creating`` (v3 §1): the id is minted and saved; whether the create reached Magickit is not
  known. Recovery never re-creates: it sends the idempotent ``withdraw`` and follows its answer
  (v4 §3) — ``withdrawn`` → the old id never runs, select again under a new id; ``claimed`` →
  ``claimed``; ``completed`` → ``posting``.
* ``sent`` (v5 §1): ``status`` each tick. ``pending`` waits (no re-delivery, test (i)); when the
  caller says the D5 pre-claim condition holds it sends ``withdraw`` and re-selects only on
  ``withdrawn``. ``rejected`` (a pre-claim refusal, msg-10850 §2) is re-selected like
  ``withdrawn``.
* ``claimed``: ``status`` each tick. When the executor's report has expired the request is lost
  (D5: park as 「実行機喪失」, never an automatic retry).
* ``posting`` (v6 §2): the result is fetched by ``status`` (it is in Magickit until ``ack``) and
  posted with ``idempotency_key = "remote:" + request_id``. A re-send after a crash is answered
  from the stored post; nothing is posted twice (Magickit #175). Unreachable → stay ``posting``.
* ``posted`` (v5 §2): never fetch the result again; ``ack`` (idempotent) and remove the record.

The posted body is :func:`compose_remote_post` of the fetched result and the record only, so the
re-sent call after a restart is byte-identical to the first one (msg-12065 §2). From a replayed
answer only the msg-id is read; it carries no body (msg-12063 §2), and the handoff is read from
the body this module composed (:attr:`Posted.body`).

**Chatroom producer (OBL-CHATROOM-PRODUCER-READER-SURFACE).** The post is the turn's reply; its
reader is the thread's participants, and the Conductor's handoff reads its last line. When the
thread is gone (:class:`~spirrow_mindwire.magickit.client.ThreadResolvedError`) the surface taken
is (1), a durable operator log: the whole composed body is logged at ERROR with the request id,
then the result is acked and the record removed, so one resolved thread cannot hold every other
dispatch behind it. Pinned by
``tests/test_executor_remote.py::test_resolved_thread_logs_body_acks_and_clears``.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Literal, Protocol

from ..magickit.client import ThreadResolvedError
from ..source_marker import append_executor_marker

logger = logging.getLogger(__name__)

RemoteState = Literal["creating", "sent", "claimed", "posting", "posted"]
REMOTE_STATES: tuple[RemoteState, ...] = ("creating", "sent", "claimed", "posting", "posted")

INFLIGHT_FILENAME = "executor-pool-inflight.json"
INFLIGHT_VERSION = 1

#: The prefix of the post's idempotency key (v6 §1).
IDEMPOTENCY_PREFIX = "remote:"


def idempotency_key(request_id: str) -> str:
    return IDEMPOTENCY_PREFIX + request_id


def new_request_id() -> str:
    """A caller-chosen id (v3 §1). 32 hex characters fit Magickit's ``[A-Za-z0-9_-]{1,64}``."""
    return uuid.uuid4().hex


# --- the record --------------------------------------------------------------------------------


@dataclass(frozen=True)
class InflightRemote:
    """The one remote turn in flight (phase 1 runs one thread at a time, design v1 §0)."""

    request_id: str
    project: str
    thread_id: str
    executor: str
    tag: str
    handoff_msg_id: str
    author: str
    role: str
    state: RemoteState
    payload: Mapping[str, Any] = field(default_factory=dict)
    posted_msg_id: str | None = None


class InflightStore:
    """``<state_dir>/executor-pool-inflight.json`` — written atomically before each step.

    A missing file is "nothing in flight". An unreadable file raises: the Conductor must not
    guess whether a remote turn is running (v2 §3, fail-closed).
    """

    def __init__(self, state_dir: Path) -> None:
        self.path = state_dir / INFLIGHT_FILENAME

    def load(self) -> InflightRemote | None:
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != INFLIGHT_VERSION:
            raise ValueError(f"{self.path}: unsupported inflight record (version != 1)")
        rec = data.get("inflight")
        if rec is None:
            return None
        if not isinstance(rec, dict) or rec.get("state") not in REMOTE_STATES:
            raise ValueError(f"{self.path}: malformed inflight record")
        return InflightRemote(**rec)

    def save(self, rec: InflightRemote | None) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        body = {"version": INFLIGHT_VERSION, "inflight": None if rec is None else asdict(rec)}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


# --- the two boundaries ------------------------------------------------------------------------


class TurnRequestUnreachableError(RuntimeError):
    """Magickit did not answer (transport error, timeout, 5xx). The step is retried next tick."""


class TurnRequestConflictError(RuntimeError):
    """Magickit answered a named 409 (``request_id_mismatch``, ``thread_occupied``,
    ``executor_reserved``, ``not_completed``)."""

    def __init__(self, error: str) -> None:
        self.error = error
        super().__init__(f"turn request refused: {error}")


@dataclass(frozen=True)
class RequestRow:
    """One turn-request row as Magickit returns it. ``status`` is one of ``pending``,
    ``claimed``, ``completed``, ``acked``, ``rejected``, ``withdrawn``, ``lost``."""

    request_id: str
    status: str
    result: Mapping[str, Any] | None = None
    reject_reason: str | None = None


WithdrawOutcome = Literal["withdrawn", "claimed", "completed"]


class TurnRequestClient(Protocol):
    """The Conductor's calls on Magickit's ``/v1/executor-pool/turn-requests`` (#158)."""

    async def create(
        self,
        *,
        request_id: str,
        project: str,
        thread_id: str,
        executor: str,
        tag: str,
        payload: Mapping[str, Any],
    ) -> RequestRow: ...

    async def withdraw(
        self, *, request_id: str, project: str, thread_id: str, executor: str
    ) -> tuple[WithdrawOutcome, RequestRow]: ...

    async def status(self, request_id: str) -> RequestRow | None: ...

    async def ack(self, request_id: str) -> RequestRow | None: ...

    async def mark_lost(self, request_id: str) -> bool: ...


@dataclass(frozen=True)
class PostAnswer:
    """The posted message's id. ``replayed`` = answered from a stored post (no body read)."""

    msg_id: str
    replayed: bool = False


class RemotePoster(Protocol):
    """Posts the remote turn's reply with an idempotency key (Magickit #175)."""

    async def post(
        self,
        *,
        project: str,
        thread_id: str,
        author: str,
        role: str,
        body: str,
        reply_to: str,
        idempotency_key: str,
    ) -> PostAnswer: ...


# --- the composed post -------------------------------------------------------------------------


def compose_remote_post(result: Mapping[str, Any], rec: InflightRemote) -> str:
    """The body posted for a completed remote turn: the executor's body and the D17 line.

    A pure function of the fetched result and the saved record (msg-12065 §2): no clock, no
    hostname, nothing that differs after a restart. Pinned by
    ``tests/test_executor_remote.py::test_compose_is_deterministic``.
    """
    body = result.get("body")
    if not isinstance(body, str):
        body = ""
    return append_executor_marker(body, executor=rec.executor, request_id=rec.request_id)


# --- step outcomes -----------------------------------------------------------------------------


@dataclass(frozen=True)
class Idle:
    """Nothing in flight: the caller selects as usual."""


@dataclass(frozen=True)
class Pending:
    """Still in flight; no new dispatch this tick (v2 §3). ``detail`` says what it waits for."""

    detail: str


@dataclass(frozen=True)
class Reselect:
    """The request will never run; the record is gone. Select again under a new id."""

    detail: str


@dataclass(frozen=True)
class Posted:
    """The reply is posted and acked; the record is gone. ``body`` is what was sent — the
    handoff is read from it, never from a replayed answer (msg-12063 §2)."""

    msg_id: str
    body: str
    result: Mapping[str, Any]
    replayed: bool


@dataclass(frozen=True)
class RemotePark:
    """Park the thread (D5 「実行機喪失」, a failed turn). The record is gone."""

    code: str
    reason: str


StepOutcome = Idle | Pending | Reselect | Posted | RemotePark


# --- the driver --------------------------------------------------------------------------------


class RemoteTurnDriver:
    """Moves the one ``inflight_remote`` record a step per tick.

    ``executor_live(name)`` answers whether the executor's report is fresh (§7 (a)); it decides
    the D5 lost / re-route conditions. Pinned by ``tests/test_executor_remote.py``.
    """

    def __init__(
        self,
        *,
        store: InflightStore,
        requests: TurnRequestClient,
        poster: RemotePoster,
        executor_live: Callable[[str], bool],
        on_posted: Callable[[Posted, InflightRemote], Awaitable[None]] | None = None,
    ) -> None:
        self._store = store
        self._requests = requests
        self._poster = poster
        self._live = executor_live
        self._on_posted = on_posted

    def inflight(self) -> InflightRemote | None:
        return self._store.load()

    async def start(
        self,
        *,
        project: str,
        thread_id: str,
        executor: str,
        tag: str,
        handoff_msg_id: str,
        author: str,
        role: str,
        payload: Mapping[str, Any],
        request_id: str | None = None,
    ) -> StepOutcome:
        """Save ``creating`` first, then create (v3 §1). A save that fails raises before any
        request exists (fail-closed). An unanswered create stays ``creating``; the next tick's
        :meth:`step` withdraws it."""
        if self._store.load() is not None:
            raise RuntimeError("a remote turn is already in flight; step it first")
        rec = InflightRemote(
            request_id=request_id or new_request_id(),
            project=project,
            thread_id=thread_id,
            executor=executor,
            tag=tag,
            handoff_msg_id=handoff_msg_id,
            author=author,
            role=role,
            state="creating",
            payload=dict(payload),
        )
        self._store.save(rec)
        try:
            await self._requests.create(
                request_id=rec.request_id,
                project=project,
                thread_id=thread_id,
                executor=executor,
                tag=tag,
                payload=rec.payload,
            )
        except TurnRequestUnreachableError as exc:
            return Pending(f"create unanswered ({exc}); withdraw next tick")
        except TurnRequestConflictError as exc:
            if exc.error == "executor_reserved":
                # Nothing was written (the reservation is judged before the insert): the
                # executor is reserved (D13), an ordinary resource wait.
                self._store.save(None)
                return Reselect(f"executor {executor} is reserved (D13)")
            raise
        self._store.save(replace(rec, state="sent"))
        return Pending(f"request {rec.request_id} sent to {executor}")

    async def step(self) -> StepOutcome:
        rec = self._store.load()
        if rec is None:
            return Idle()
        try:
            if rec.state == "creating":
                return await self._recover_creating(rec)
            if rec.state == "sent":
                return await self._poll_sent(rec)
            if rec.state == "claimed":
                return await self._poll_claimed(rec)
            if rec.state == "posting":
                return await self._post(rec)
            return await self._ack(rec)
        except TurnRequestUnreachableError as exc:
            logger.error(
                "remote turn %s (%s, state=%s): Magickit unreachable — no new dispatch until it "
                "answers: %s",
                rec.request_id,
                rec.thread_id,
                rec.state,
                exc,
            )
            return Pending(f"Magickit unreachable in state {rec.state}")

    # -- per state --

    async def _withdraw_and_follow(self, rec: InflightRemote, why: str) -> StepOutcome:
        outcome, row = await self._requests.withdraw(
            request_id=rec.request_id,
            project=rec.project,
            thread_id=rec.thread_id,
            executor=rec.executor,
        )
        if outcome == "withdrawn":
            self._store.save(None)
            return Reselect(f"request {rec.request_id} withdrawn ({why})")
        if outcome == "claimed":
            self._store.save(replace(rec, state="claimed"))
            return Pending(f"request {rec.request_id} already claimed by {rec.executor}")
        return await self._on_finished(rec, row)

    async def _recover_creating(self, rec: InflightRemote) -> StepOutcome:
        return await self._withdraw_and_follow(rec, "create outcome unknown")

    async def _poll_sent(self, rec: InflightRemote) -> StepOutcome:
        row = await self._requests.status(rec.request_id)
        if row is None:
            # The create was answered, so the row exists; a 404 is not a state the design has.
            logger.error("remote turn %s: Magickit has no such request", rec.request_id)
            return Pending(f"request {rec.request_id} not found")
        if row.status == "pending":
            if not self._live(rec.executor):
                # D5: before the claim the turn may go to another executor — via withdraw only.
                return await self._withdraw_and_follow(rec, f"{rec.executor} offline before claim")
            return Pending(f"request {rec.request_id} pending on {rec.executor}")
        if row.status == "rejected":
            self._store.save(None)
            return Reselect(
                f"request {rec.request_id} rejected by {rec.executor} before claim: "
                f"{row.reject_reason or '-'}"
            )
        if row.status == "withdrawn":
            logger.error(
                "remote turn %s was withdrawn without this Conductor withdrawing it; it will "
                "never run — selecting again",
                rec.request_id,
            )
            self._store.save(None)
            return Reselect(f"request {rec.request_id} withdrawn by someone else")
        if row.status == "claimed":
            self._store.save(replace(rec, state="claimed"))
            return Pending(f"request {rec.request_id} claimed by {rec.executor}")
        return await self._on_finished(rec, row)

    async def _poll_claimed(self, rec: InflightRemote) -> StepOutcome:
        row = await self._requests.status(rec.request_id)
        if row is None:
            logger.error("remote turn %s: Magickit has no such request", rec.request_id)
            return Pending(f"request {rec.request_id} not found")
        if row.status == "claimed":
            if self._live(rec.executor):
                return Pending(f"request {rec.request_id} running on {rec.executor}")
            await self._requests.mark_lost(rec.request_id)
            return self._park_lost(rec)
        return await self._on_finished(rec, row)

    async def _on_finished(self, rec: InflightRemote, row: RequestRow) -> StepOutcome:
        if row.status == "lost":
            return self._park_lost(rec)
        if row.status == "completed":
            posting = replace(rec, state="posting")
            self._store.save(posting)
            return await self._post(posting)
        if row.status == "acked":
            # Only this Conductor acks, and only from ``posted``; reaching here means the record
            # was older than the ack. The post exists (it preceded the ack): finish.
            self._store.save(None)
            return Pending(f"request {rec.request_id} already acked; record removed")
        logger.error("remote turn %s: unexpected status %s", rec.request_id, row.status)
        return Pending(f"request {rec.request_id} in unexpected status {row.status}")

    def _park_lost(self, rec: InflightRemote) -> RemotePark:
        self._store.save(None)
        return RemotePark(
            code="executor.lost",
            reason=f"実行機喪失: {rec.executor} (request {rec.request_id})",
        )

    async def _post(self, rec: InflightRemote) -> StepOutcome:
        row = await self._requests.status(rec.request_id)
        if row is not None and row.status == "acked":
            # Acked before the record was removed (the failed-turn path): nothing left to post.
            self._store.save(None)
            return Pending(f"request {rec.request_id} already acked; record removed")
        if row is None or row.status != "completed" or row.result is None:
            status = "missing" if row is None else row.status
            logger.error(
                "remote turn %s in posting, but its result is not fetchable (status %s)",
                rec.request_id,
                status,
            )
            return Pending(f"request {rec.request_id} result not fetchable ({status})")
        result = row.result
        if result.get("ok") is False:
            # The turn failed on the executor. No reply exists to post; park with its error.
            await self._ack_and_clear(rec)
            return RemotePark(
                code="executor.turn_failed",
                reason=f"remote turn failed on {rec.executor}: {result.get('error') or '-'}",
            )
        body = compose_remote_post(result, rec)
        try:
            answer = await self._poster.post(
                project=rec.project,
                thread_id=rec.thread_id,
                author=rec.author,
                role=rec.role,
                body=body,
                reply_to=rec.handoff_msg_id,
                idempotency_key=idempotency_key(rec.request_id),
            )
        except ThreadResolvedError:
            # Fallback surface (1): the durable operator log. See the module docstring.
            logger.error(
                "remote turn %s: thread %s/%s is resolved; the reply is kept here instead:\n%s",
                rec.request_id,
                rec.project,
                rec.thread_id,
                body,
            )
            await self._ack_and_clear(rec)
            return RemotePark(
                code="executor.thread_resolved",
                reason=f"thread resolved before remote reply {rec.request_id} was posted",
            )
        except TurnRequestUnreachableError:
            raise
        except Exception as exc:
            # Undelivered or refused post: stay ``posting``; the next tick re-sends under the
            # same key (v6 §2: 届かない場合は posting のまま、次の tick で同じ key で送り直す).
            logger.error("remote turn %s: post not confirmed: %s", rec.request_id, exc)
            return Pending(f"request {rec.request_id} post not confirmed")
        posted = replace(rec, state="posted", posted_msg_id=answer.msg_id)
        self._store.save(posted)
        outcome = Posted(msg_id=answer.msg_id, body=body, result=result, replayed=answer.replayed)
        if self._on_posted is not None:
            await self._on_posted(outcome, posted)
        await self._ack_and_clear(posted)
        return outcome

    async def _ack(self, rec: InflightRemote) -> StepOutcome:
        """``posted``: never fetch the result again (v5 §2); ack and remove the record."""
        await self._ack_and_clear(rec)
        return Pending(f"request {rec.request_id} acked after restart")

    async def _ack_and_clear(self, rec: InflightRemote) -> None:
        try:
            await self._requests.ack(rec.request_id)
        except TurnRequestConflictError as exc:
            logger.error("remote turn %s: ack refused (%s)", rec.request_id, exc.error)
            raise
        # ``None`` (404) means Magickit has no row to settle; nothing is left to ack.
        self._store.save(None)


__all__ = [
    "IDEMPOTENCY_PREFIX",
    "INFLIGHT_FILENAME",
    "Idle",
    "InflightRemote",
    "InflightStore",
    "Pending",
    "PostAnswer",
    "Posted",
    "RemotePark",
    "RemotePoster",
    "RemoteTurnDriver",
    "RequestRow",
    "Reselect",
    "StepOutcome",
    "TurnRequestClient",
    "TurnRequestConflictError",
    "TurnRequestUnreachableError",
    "WithdrawOutcome",
    "compose_remote_post",
    "idempotency_key",
    "new_request_id",
]
