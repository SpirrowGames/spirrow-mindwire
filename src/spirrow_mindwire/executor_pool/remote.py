"""The Conductor's side of a remote turn (ADR-2026-10-09-23 unit 4c; design v6, thread
T-adr23-unit4-remote-executors-voxel-dev-and-proof-dev).

One remote turn is one ``inflight_remote`` record, saved locally before every step that talks to
Magickit, and moved through::

    creating → sent → claimed → posting → posted | parked → (settled by the caller) → removed

* ``creating`` (v3 §1): the id is minted and saved; whether the create reached Magickit is not
  known. Recovery never re-creates: it sends the idempotent ``withdraw`` and follows its answer
  (v4 §3) — ``withdrawn`` → the old id never runs, select again under a new id; ``claimed`` →
  ``claimed``; ``completed`` → ``posting``.
* ``sent`` (v5 §1): ``status`` each tick. ``pending`` waits (no re-delivery, test (i)); when the
  caller says the D5 pre-claim condition holds it sends ``withdraw`` and re-selects only on
  ``withdrawn``. ``rejected`` (a pre-claim refusal, msg-10850 §2) is re-selected like
  ``withdrawn``.
* ``claimed``: ``status`` each tick. When the executor's report has expired the request is
  declared lost (D5: park as 「実行機喪失」, never an automatic retry) — but only when Magickit
  accepts the ``lost`` transition; a refused one means the row moved (e.g. it completed), and
  the record stays ``claimed`` to be polled again.
* ``posting`` (v6 §2): the result is fetched by ``status`` (it is in Magickit until ``ack``) and
  posted with ``idempotency_key = "remote:" + request_id``. A re-send after a crash is answered
  from the stored post; nothing is posted twice (Magickit #175). Unreachable → stay ``posting``.
  A result that is not of the documented shape stays ``posting`` (not acked, not posted) and is
  logged at ERROR on every tick.
* ``posted`` / ``parked`` — terminal. The outcome (the posted msg-id and body, or the park code
  and reason) is saved in the record *before* ``ack``, so neither a lost ack answer nor a crash
  can drop it. :meth:`RemoteTurnDriver.step` returns the saved outcome on every tick, without
  fetching the result again (v5 §2), until the caller has recorded it and calls
  :meth:`RemoteTurnDriver.settle`; the ack is sent (and re-sent) independently of that delivery.

The posted body is :func:`compose_remote_post` of the fetched result and the record only, so the
re-sent call after a restart carries the same body (msg-12065 §2). The poster's other
configuration-dependent arguments (``msg_type``, ``disposition``) are fixed once, saved in the
record before the first send, and reused on every re-send. From a replayed answer only the
msg-id is read; it carries no body (msg-12063 §2), and the handoff is read from the body this
module composed (:attr:`Posted.body`).

**Chatroom producer (OBL-CHATROOM-PRODUCER-READER-SURFACE).** The post is the turn's reply; its
reader is the thread's participants, and the Conductor's handoff reads its last line. When the
thread is gone (:class:`~spirrow_mindwire.magickit.client.ThreadResolvedError`) the surface taken
is (1), the operator log: the whole composed body is logged at ERROR with the request id, and
the same body is carried in the :class:`RemotePark` the caller receives (it stays in the record
until the caller settles it). Whether that ERROR line is *retained* is the deployment's logging
configuration (the loop's tick log), which this module does not set up: the caller's park
record is the copy this module guarantees. Pinned by
``tests/test_executor_remote.py::test_resolved_thread_logs_body_and_parks_with_it``.
"""

from __future__ import annotations

import json
import logging
import os
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Any, Literal, Protocol, get_args

from ..magickit.client import ThreadResolvedError
from ..source_marker import append_executor_marker
from .remote_dispatch import forget_dispatch, record_dispatch

logger = logging.getLogger(__name__)

RemoteState = Literal["creating", "sent", "claimed", "posting", "posted", "parked"]
REMOTE_STATES: tuple[RemoteState, ...] = get_args(RemoteState)
#: The states whose outcome is decided and saved in the record (:attr:`InflightRemote.outcome`).
TERMINAL_STATES: tuple[RemoteState, ...] = ("posted", "parked")

INFLIGHT_FILENAME = "executor-pool-inflight.json"
INFLIGHT_VERSION = 1
#: The multi-record form (design v5 §5, T-adr23-unit5-parallel-dispatch-configurable-n).
INFLIGHT_VERSION_MULTI = 2

#: The prefix of the post's idempotency key (v6 §1).
IDEMPOTENCY_PREFIX = "remote:"


def idempotency_key(request_id: str) -> str:
    return IDEMPOTENCY_PREFIX + request_id


def new_request_id() -> str:
    """A fresh id (v3 §1). 32 hex characters fit Magickit's ``[A-Za-z0-9_-]{1,64}``."""
    return uuid.uuid4().hex


#: The park of a create refused with ``request_id_mismatch``; never sends an ack.
REQUEST_ID_CONFLICT = "executor.request_id_conflict"


# --- the record --------------------------------------------------------------------------------


@dataclass(frozen=True)
class InflightRemote:
    """The one remote turn in flight (phase 1 runs one thread at a time, design v1 §0).

    The request payload is not kept: recovery never re-creates a request (v3 §3), so only the
    fields a later step reads are saved.

    * ``post_options`` — the poster's configuration-dependent arguments, fixed before the first
      send and reused on every re-send (:meth:`RemotePoster.post_options`).
    * ``outcome`` — set with a terminal state, and its form is the state's (the state is the one
      discriminator): ``posted`` → ``{"msg_id", "body", "result", "replayed"}``, ``parked`` →
      ``{"code", "reason", "body"}`` (``body`` a string or ``null``). ``None`` otherwise.
    * ``acked`` — Magickit's row needs no (further) ``ack``.
    * ``delivered`` — the caller has settled the outcome; only the ack may remain.

    ``acked`` and ``delivered`` are ``False`` in every non-terminal state.
    """

    request_id: str
    project: str
    thread_id: str
    executor: str
    tag: str
    handoff_msg_id: str
    author: str
    role: str
    state: RemoteState
    post_options: Mapping[str, Any] | None = None
    outcome: Mapping[str, Any] | None = None
    acked: bool = False
    delivered: bool = False


_STR_FIELDS = (
    "request_id",
    "project",
    "thread_id",
    "executor",
    "tag",
    "handoff_msg_id",
    "author",
    "role",
)
#: The outcome form of each terminal state: key → the type(s) its value must have.
_OUTCOME_FORMS: dict[str, dict[str, tuple[type, ...]]] = {
    "posted": {"msg_id": (str,), "body": (str,), "result": (dict,), "replayed": (bool,)},
    "parked": {"code": (str,), "reason": (str,), "body": (str, type(None))},
}


def record_problem(rec: InflightRemote) -> str | None:
    """Why a loaded record is not well-formed, or ``None``.

    The dataclass does not enforce its annotations, so a hand-edited or corrupted file could
    carry ``"delivered": "false"`` (truthy) or an outcome missing a field — and the driver acks
    a terminal record before reading its outcome. Every field is therefore checked by type,
    the settlement flags must be real booleans, a non-terminal record carries no outcome and
    no settlement, and a terminal record's outcome has exactly its state's form (a posted
    outcome's ``result`` also passes :func:`result_problem` with ``ok`` true). Pinned by
    ``tests/test_executor_remote.py::test_malformed_terminal_record_raises_before_any_ack``.
    """
    for name in _STR_FIELDS:
        if not isinstance(getattr(rec, name), str):
            return f"{name} is not a string"
    if not isinstance(rec.acked, bool) or not isinstance(rec.delivered, bool):
        return "acked / delivered are not booleans"
    if rec.post_options is not None and not isinstance(rec.post_options, dict):
        return "post_options is not an object"
    form = _OUTCOME_FORMS.get(rec.state)
    if form is None:
        if rec.outcome is not None or rec.acked or rec.delivered:
            return f"non-terminal state {rec.state} carries an outcome or a settlement"
        return None
    out = rec.outcome
    if not isinstance(out, dict):
        return f"terminal state {rec.state} without its outcome"
    if set(out) != set(form):
        return f"{rec.state} outcome has keys {sorted(out)}, expected {sorted(form)}"
    for key, types in form.items():
        if not isinstance(out[key], types):
            return f"{rec.state} outcome field {key} has the wrong type"
    if rec.state == "parked" and out["code"] == REQUEST_ID_CONFLICT and rec.acked is not True:
        # Its row is another request's. Pinned by
        # tests/test_executor_remote.py::test_malformed_terminal_record_raises_before_any_ack.
        return f"{REQUEST_ID_CONFLICT} park is not acked; its row is another request's"
    if rec.state == "posted":
        # Only a successful result of the documented shape is ever posted (``_post`` routes
        # a failed or malformed one elsewhere), so a saved one that is not must not be acked.
        problem = result_problem(out["result"])
        if problem is not None:
            return f"posted outcome result: {problem}"
        if out["result"]["ok"] is not True:
            return "posted outcome result is not a successful one"
    return None


@dataclass(frozen=True)
class InflightEntry:
    """One record of the v2 store with its slot number ``instance_id`` (``{role}-{k}``, k ≥ 1).

    ``instance_id`` is kept beside :class:`InflightRemote`, not in it, so the v1 file the
    single-record path writes stays byte-for-byte what it was (INV-0).
    """

    instance_id: str
    record: InflightRemote


def instance_id_problem(entry: InflightEntry) -> str | None:
    """Why an entry's ``instance_id`` is not ``{role}-{k}`` with an integer k ≥ 1, or ``None``.

    The number is not compared with the current N: a record numbered before N was lowered is
    still a valid one (Obj-2-2). Pinned by
    ``tests/test_executor_inflight_v2.py::test_v2_duplicates_and_bad_records_raise``.
    """
    iid = entry.instance_id
    if not isinstance(iid, str):
        return "instance_id is missing or not a string"
    prefix = entry.record.role + "-"
    if not iid.startswith(prefix):
        return f"instance_id {iid!r} does not belong to role {entry.record.role!r}"
    number = iid[len(prefix) :]
    if not (number.isascii() and number.isdigit()) or number.startswith("0"):
        return f"instance_id {iid!r} does not end in an integer of 1 or more"
    return None


class InflightStore:
    """``<state_dir>/executor-pool-inflight.json`` — written atomically before each step.

    A missing file is "nothing in flight", and so is a file whose ``inflight`` field is an
    explicit ``null`` (what :meth:`save` writes when clearing). Anything else that is not a
    well-formed record — unreadable JSON, another version, a missing ``inflight`` field, an
    unknown state, any field failing :func:`record_problem` — raises: the Conductor must not guess
    whether a remote turn is running (v2 §3, fail-closed). Pinned by
    ``tests/test_executor_remote.py::test_malformed_inflight_file_raises``.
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
        if "inflight" not in data:
            raise ValueError(f"{self.path}: inflight record has no 'inflight' field")
        rec = data["inflight"]
        if rec is None:
            return None
        if not isinstance(rec, dict) or rec.get("state") not in REMOTE_STATES:
            raise ValueError(f"{self.path}: malformed inflight record")
        try:
            loaded = InflightRemote(**rec)
        except TypeError as exc:
            raise ValueError(f"{self.path}: malformed inflight record: {exc}") from exc
        problem = record_problem(loaded)
        if problem is not None:
            raise ValueError(f"{self.path}: malformed inflight record: {problem}")
        return loaded

    # --- v2: several records, each with its ``instance_id`` (design v5 §5) -------------------

    def load_all(self) -> list[InflightEntry]:
        """Every record in flight, as entries; v1 and v2 files are both read.

        The input form is checked per version first: v1 goes through :meth:`load` unchanged
        (``null`` or one record, its own :func:`record_problem` check), and its one record is
        read as ``instance_id = {role}-1``; v2 must carry a list. Only after both are brought to
        the list form do the shared checks run — :func:`instance_id_problem` on every entry and
        no duplicate ``request_id`` / ``instance_id`` / ``project`` — and any failure raises for
        the whole file. Pinned by
        ``tests/test_executor_inflight_v2.py::test_v1_single_record_reads_as_role_1`` and
        ``tests/test_executor_inflight_v2.py::test_v2_duplicates_and_bad_records_raise``.
        """
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return []
        data = json.loads(raw)
        version = data.get("version") if isinstance(data, dict) else None
        if version == INFLIGHT_VERSION:
            one = self.load()
            entries = [] if one is None else [InflightEntry(f"{one.role}-1", one)]
        elif version == INFLIGHT_VERSION_MULTI:
            if "inflight" not in data or not isinstance(data["inflight"], list):
                raise ValueError(f"{self.path}: v2 inflight record is not a list")
            entries = [self._entry(item) for item in data["inflight"]]
        else:
            raise ValueError(f"{self.path}: unsupported inflight record (version not 1 or 2)")
        for entry in entries:
            problem = instance_id_problem(entry)
            if problem is not None:
                raise ValueError(f"{self.path}: malformed inflight record: {problem}")
        columns = {
            "request_id": [e.record.request_id for e in entries],
            "instance_id": [e.instance_id for e in entries],
            "project": [e.record.project for e in entries],
        }
        for name, values in columns.items():
            if len(values) != len(set(values)):
                raise ValueError(f"{self.path}: duplicate {name} in inflight records")
        return entries

    def _entry(self, item: Any) -> InflightEntry:
        if not isinstance(item, dict) or item.get("state") not in REMOTE_STATES:
            raise ValueError(f"{self.path}: malformed inflight record")
        fields = dict(item)
        instance_id = fields.pop("instance_id", None)
        try:
            rec = InflightRemote(**fields)
        except TypeError as exc:
            raise ValueError(f"{self.path}: malformed inflight record: {exc}") from exc
        problem = record_problem(rec)
        if problem is not None:
            raise ValueError(f"{self.path}: malformed inflight record: {problem}")
        return InflightEntry(instance_id, rec)

    def save_all(self, entries: list[InflightEntry], max_inflight_turns: int) -> None:
        """Write every entry, atomically, in the v1 form where it loses nothing (INV-0).

        v1 is written only when ``max_inflight_turns`` is 1 and the entries are empty or one
        entry whose ``instance_id`` is exactly ``{role}-1``: v1 has no ``instance_id`` and
        reads back as ``{role}-1``, so anything else (``implementer-2`` left after N went from 2
        to 1, say) stays v2 and keeps its number (Obj-2-2 / Obj-3-2). Pinned by
        ``tests/test_executor_inflight_v2.py::test_n1_v1_form_is_byte_identical`` and
        ``tests/test_executor_inflight_v2.py::test_shrink_keeps_instance_id_across_reload``.
        """
        if max_inflight_turns == 1 and (
            not entries
            or (len(entries) == 1 and entries[0].instance_id == f"{entries[0].record.role}-1")
        ):
            self.save(entries[0].record if entries else None)
            return
        body = {
            "version": INFLIGHT_VERSION_MULTI,
            "inflight": [{**asdict(e.record), "instance_id": e.instance_id} for e in entries],
        }
        self._write(body)

    def _write(self, body: Mapping[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(body, indent=2, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)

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
    #: Magickit's stored row state (``done`` for a completed row) and its ``completion_auth``
    #: column, both kept exactly as decoded from JSON (any type) so that
    #: :func:`completed_with_claim_token` can judge them strictly.
    state: Any = None
    completion_auth: Any = None


def completed_with_claim_token(row: RequestRow) -> bool:
    """Whether ``row`` may ground an automatic recovery: its ``state`` is ``"done"`` and its
    ``completion_auth`` is the ``str`` ``"token"`` exactly (msg-13354 §1).

    ``completion_auth='token'`` shows only that the completion carried that claim's token, not
    who the executor is (Magickit D5). Every other value — ``None``, a missing field, ``True``,
    ``"TOKEN"``, ``"token "``, ``""``, ``1``, or ``"token"`` on a row that is not ``done`` —
    answers ``False``. Pinned by
    ``tests/test_executor_remote_magickit.py::test_completed_with_claim_token_is_strict``.
    """
    return (
        type(row.state) is str
        and row.state == "done"
        and type(row.completion_auth) is str
        and row.completion_auth == "token"
    )


WithdrawOutcome = Literal["withdrawn", "claimed", "completed"]


class TurnRequestClient(Protocol):
    """The Conductor's calls on Magickit's ``/v1/executor-pool/turn-requests`` (#158).

    Every row an implementation returns belongs to the request id it was asked about; an
    answer about another id is a contract break the implementation raises on.
    """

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
    """Posts the remote turn's reply with an idempotency key (Magickit #175).

    :meth:`post_options` returns the arguments that depend on the poster's configuration (JSON
    values). The driver saves them before the first :meth:`post` and passes the saved ones on
    every re-send, so a restart under another configuration re-sends what was stored.
    """

    def post_options(self, *, body: str) -> Mapping[str, Any]: ...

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
        options: Mapping[str, Any],
    ) -> PostAnswer: ...


# --- the result and the composed post ----------------------------------------------------------


def result_problem(result: Mapping[str, Any]) -> str | None:
    """Why a completed result is not of the documented shape, or ``None``.

    ``ok`` must be a bool; a successful result (``ok`` true) must carry its ``body`` as a
    string. Pinned by ``tests/test_executor_remote.py::test_malformed_result_is_kept_not_posted``.
    """
    ok = result.get("ok")
    if not isinstance(ok, bool):
        return f"'ok' is not a bool: {ok!r}"
    if ok and not isinstance(result.get("body"), str):
        return f"successful result has no string 'body': {result.get('body')!r}"
    return None


def compose_remote_post(result: Mapping[str, Any], rec: InflightRemote) -> str:
    """The body posted for a completed remote turn: the executor's body and the D17 line.

    A pure function of the fetched result and the saved record (msg-12065 §2): no clock, no
    hostname, nothing that differs after a restart. Pinned by
    ``tests/test_executor_remote.py::test_compose_is_deterministic``. A result without a string
    ``body`` raises (:func:`result_problem` is checked first).
    """
    body = result.get("body")
    if not isinstance(body, str):
        raise TypeError(f"remote result body is not a string: {body!r}")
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
    """The reply is posted. ``body`` is what was sent — the handoff is read from it, never from
    a replayed answer (msg-12063 §2). Returned on every tick until the caller calls
    :meth:`RemoteTurnDriver.settle` with ``request_id``; the caller must treat a repeat as the
    same outcome."""

    request_id: str
    msg_id: str
    body: str
    result: Mapping[str, Any]
    replayed: bool


@dataclass(frozen=True)
class RemotePark:
    """Park the thread (D5 「実行機喪失」, a failed turn, a resolved thread). Returned on every
    tick until :meth:`RemoteTurnDriver.settle`. ``body`` is the composed reply when one exists
    but could not be posted (the resolved thread)."""

    request_id: str
    code: str
    reason: str
    body: str | None = None


StepOutcome = Idle | Pending | Reselect | Posted | RemotePark


# --- the driver --------------------------------------------------------------------------------


class RemoteTurnDriver:
    """Moves the one ``inflight_remote`` record a step per tick.

    ``executor_live(name)`` answers whether the executor's report is fresh (§7 (a)); it decides
    the D5 lost / re-route conditions. A terminal outcome (:class:`Posted`, :class:`RemotePark`)
    is returned on every :meth:`step` until the caller, having recorded it durably, calls
    :meth:`settle`; until then no new dispatch starts. Pinned by
    ``tests/test_executor_remote.py::test_outcome_is_redelivered_until_settled``.

    Request ids are minted by ``new_id`` (tests inject it), never taken from a caller: a
    withdrawal cannot prove ownership. Pinned by
    ``tests/test_executor_remote.py::test_start_takes_no_caller_id_and_mints_fresh_ones``.
    """

    def __init__(
        self,
        *,
        store: InflightStore,
        requests: TurnRequestClient,
        poster: RemotePoster,
        executor_live: Callable[[str], bool],
        new_id: Callable[[], str] = new_request_id,
    ) -> None:
        self._store = store
        self._requests = requests
        self._poster = poster
        self._live = executor_live
        self._new_id = new_id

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
    ) -> StepOutcome:
        """Save ``creating`` first, then create (v3 §1). A save that fails raises before any
        request exists (fail-closed). An unanswered create stays ``creating``; the next tick's
        :meth:`step` withdraws it.

        Before anything is saved or sent, the driver itself records the dispatch (4c-3b, PR #761
        gate round 2 objection 1): :func:`.remote_dispatch.record_dispatch` writes the
        ``remote-dispatch-ledger.json`` entry, then the ``conductor-inflight.json`` row
        (``transport=remote``), keyed by the minted request id as the run id. There is no way to
        start a turn without it. If recording fails, nothing is saved and no request is created.
        Pinned by ``tests/test_executor_remote_dispatch.py::test_every_start_records_before_create``
        and ``tests/test_executor_remote_dispatch.py::test_record_failure_sends_no_request``."""
        if self._store.load() is not None:
            raise RuntimeError("a remote turn is already in flight; step it first")
        request_id = self._new_id()
        record_dispatch(
            self._store.path.parent,
            run_id=request_id,
            project=project,
            thread_id=thread_id,
            executor=executor,
        )
        rec = InflightRemote(
            request_id=request_id,
            project=project,
            thread_id=thread_id,
            executor=executor,
            tag=tag,
            handoff_msg_id=handoff_msg_id,
            author=author,
            role=role,
            state="creating",
        )
        self._store.save(rec)
        try:
            await self._requests.create(
                request_id=rec.request_id,
                project=project,
                thread_id=thread_id,
                executor=executor,
                tag=tag,
                payload=payload,
            )
        except TurnRequestUnreachableError as exc:
            return Pending(f"create unanswered ({exc}); withdraw next tick")
        except TurnRequestConflictError as exc:
            if exc.error == "executor_reserved":
                # Nothing was written (the reservation is judged before the insert): the
                # executor is reserved (D13), an ordinary resource wait. Pinned by
                # tests/test_executor_remote.py::test_reserved_executor_clears_and_reselects.
                self._store.save(None)
                self._forget(rec)
                return Reselect(f"executor {executor} is reserved (D13)")
            if exc.error == "request_id_mismatch":
                # The id is another request's: park, so no tick withdraws, polls or acks it.
                # Pinned by
                # tests/test_executor_remote.py::test_request_id_mismatch_parks_and_never_withdraws.
                # Nothing of ours was created, so this dispatch's records are dropped too — but
                # only after the parked state is saved (PR #761 gate round 4, objection 3): a
                # cleanup that raises leaves ``parked``, never ``creating``, so no later tick
                # withdraws, polls or acks the other request; the records it failed to drop
                # keep stopping launches until reconciled. Pinned by tests/test_executor_remote.py::
                # test_request_id_mismatch_cleanup_failure_never_withdraws.
                return await self._finish(
                    rec,
                    "parked",
                    {
                        "code": REQUEST_ID_CONFLICT,
                        "reason": (
                            f"request id {rec.request_id} already names a different request "
                            "in Magickit; it was not created and is not withdrawn"
                        ),
                        "body": None,
                    },
                    acked=True,
                    after_save=lambda: self._forget(rec),
                )
            raise
        self._store.save(replace(rec, state="sent"))
        return Pending(f"request {rec.request_id} sent to {executor}")

    def _forget(self, rec: InflightRemote) -> None:
        forget_dispatch(
            self._store.path.parent,
            run_id=rec.request_id,
            project=rec.project,
            thread_id=rec.thread_id,
            executor=rec.executor,
        )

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
            return await self._terminal(rec)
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

    def settle(self, request_id: str) -> None:
        """The caller has durably recorded the terminal outcome of ``request_id``.

        The record is removed when Magickit's row needs no ack; otherwise it is kept as
        delivered, and the next :meth:`step` sends the ack and removes it (returning
        :class:`Idle`, or :class:`Pending` while the ack is not confirmed — Magickit
        unreachable, the ack refused, or an answer that does not report ``acked``; pinned by
        ``tests/test_executor_remote.py::test_unconfirmed_ack_still_delivers_and_stays_owed``).
        Settling a request that is no longer in flight does nothing (a repeated settle). Pinned by
        ``tests/test_executor_remote.py::test_outcome_is_redelivered_until_settled``.
        """
        rec = self._store.load()
        if rec is None:
            return
        if rec.request_id != request_id:
            raise ValueError(f"settle({request_id}): the request in flight is {rec.request_id}")
        if rec.state not in TERMINAL_STATES:
            raise ValueError(f"settle({request_id}): the request is still {rec.state}")
        self._store.save(None if rec.acked else replace(rec, delivered=True))

    # -- per state --

    async def _withdraw_and_follow(self, rec: InflightRemote, why: str) -> StepOutcome:
        outcome, row = await self._requests.withdraw(
            request_id=rec.request_id,
            project=rec.project,
            thread_id=rec.thread_id,
            executor=rec.executor,
        )
        if outcome == "withdrawn":
            # A definitive withdrawal: the request never runs, so its dispatch records go too
            # (PR #761 gate round 6, objection 4), or they would refuse every later start for the
            # thread and stop the sweep. Pinned by tests/test_executor_remote_dispatch.py::
            # test_withdrawal_clears_records_and_allows_a_fresh_start.
            self._store.save(None)
            self._forget(rec)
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
            # Rejected before claim never runs either; same cleanup as a withdrawal (round 6,
            # objection 4). Pinned by tests/test_executor_remote_dispatch.py::
            # test_rejection_and_foreign_withdrawal_clear_records.
            self._store.save(None)
            self._forget(rec)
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
            self._forget(rec)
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
            if not await self._requests.mark_lost(rec.request_id):
                # The row left ``claimed`` between the status and the transition (it completed,
                # most likely). Stay ``claimed``; the next tick reads what it became. Pinned by
                # tests/test_executor_remote.py::test_completion_racing_mark_lost_is_posted.
                return Pending(f"request {rec.request_id} changed before it could be marked lost")
            return await self._park_lost(rec)
        return await self._on_finished(rec, row)

    async def _on_finished(self, rec: InflightRemote, row: RequestRow) -> StepOutcome:
        if row.status == "lost":
            return await self._park_lost(rec)
        if row.status == "completed":
            posting = replace(rec, state="posting")
            self._store.save(posting)
            return await self._post(posting)
        if row.status == "acked":
            return await self._park_acked_elsewhere(rec)
        logger.error("remote turn %s: unexpected status %s", rec.request_id, row.status)
        return Pending(f"request {rec.request_id} in unexpected status {row.status}")

    async def _park_lost(self, rec: InflightRemote) -> StepOutcome:
        # A ``lost`` row has no result to settle: no ack is sent.
        return await self._finish(
            rec,
            "parked",
            {
                "code": "executor.lost",
                "reason": f"実行機喪失: {rec.executor} (request {rec.request_id})",
                "body": None,
            },
            acked=True,
        )

    async def _park_acked_elsewhere(self, rec: InflightRemote) -> StepOutcome:
        # Only this module acks, and only from a terminal record that already holds the
        # outcome; a non-terminal record meeting ``acked`` means someone else acked the result.
        # Whether the reply reached the thread depends on whether a send was attempted:
        # ``post_options`` is saved before the first send, so without it no post was made; with
        # it a post may have landed with its answer lost (posting is an uncertain state). Pinned
        # by tests/test_executor_remote.py::test_acked_elsewhere_after_lost_post_answer_is_unknown.
        if rec.post_options is None:
            reason = (
                f"remote result {rec.request_id} was acked elsewhere before this Conductor "
                "posted it; no reply was posted"
            )
        else:
            reason = (
                f"remote result {rec.request_id} was acked elsewhere before this Conductor "
                "confirmed its post; whether the reply reached the thread is unknown (look for "
                f"idempotency key {idempotency_key(rec.request_id)})"
            )
        logger.error(
            "remote turn %s (state %s): Magickit says acked, but this Conductor did not ack it: %s",
            rec.request_id,
            rec.state,
            reason,
        )
        return await self._finish(
            rec,
            "parked",
            {"code": "executor.result_acked_elsewhere", "reason": reason, "body": None},
            acked=True,
        )

    async def _post(self, rec: InflightRemote) -> StepOutcome:
        row = await self._requests.status(rec.request_id)
        if row is not None and row.status == "acked":
            return await self._park_acked_elsewhere(rec)
        if row is None or row.status != "completed" or row.result is None:
            status = "missing" if row is None else row.status
            logger.error(
                "remote turn %s in posting, but its result is not fetchable (status %s)",
                rec.request_id,
                status,
            )
            return Pending(f"request {rec.request_id} result not fetchable ({status})")
        result = row.result
        problem = result_problem(result)
        if problem is not None:
            # Not posted, not acked: the result stays in Magickit for the operator.
            logger.error(
                "remote turn %s: malformed result, kept unposted and unacked: %s",
                rec.request_id,
                problem,
            )
            return Pending(f"request {rec.request_id} has a malformed result ({problem})")
        if result["ok"] is False:
            # The turn failed on the executor. No reply exists to post; park with its error.
            return await self._finish(
                rec,
                "parked",
                {
                    "code": "executor.turn_failed",
                    "reason": f"remote turn failed on {rec.executor}: {result.get('error') or '-'}",
                    "body": None,
                },
                acked=False,
            )
        body = compose_remote_post(result, rec)
        options = rec.post_options
        if options is None:
            options = dict(self._poster.post_options(body=body))
            rec = replace(rec, post_options=options)
            self._store.save(rec)
        try:
            answer = await self._poster.post(
                project=rec.project,
                thread_id=rec.thread_id,
                author=rec.author,
                role=rec.role,
                body=body,
                reply_to=rec.handoff_msg_id,
                idempotency_key=idempotency_key(rec.request_id),
                options=options,
            )
        except ThreadResolvedError:
            # Fallback surface (1): the operator log, and the body in the park outcome. See the
            # module docstring.
            logger.error(
                "remote turn %s: thread %s/%s is resolved; the reply is kept here instead:\n%s",
                rec.request_id,
                rec.project,
                rec.thread_id,
                body,
            )
            return await self._finish(
                rec,
                "parked",
                {
                    "code": "executor.thread_resolved",
                    "reason": f"thread resolved before remote reply {rec.request_id} was posted",
                    "body": body,
                },
                acked=False,
            )
        except TurnRequestUnreachableError:
            raise
        except Exception as exc:
            # Undelivered or refused post: stay ``posting``; the next tick re-sends under the
            # same key (v6 §2: 届かない場合は posting のまま、次の tick で同じ key で送り直す).
            logger.error("remote turn %s: post not confirmed: %s", rec.request_id, exc)
            return Pending(f"request {rec.request_id} post not confirmed")
        return await self._finish(
            rec,
            "posted",
            {
                "msg_id": answer.msg_id,
                "body": body,
                "result": dict(result),
                "replayed": answer.replayed,
            },
            acked=False,
        )

    async def _finish(
        self,
        rec: InflightRemote,
        state: Literal["posted", "parked"],
        outcome: Mapping[str, Any],
        *,
        acked: bool,
        after_save: Callable[[], None] | None = None,
    ) -> StepOutcome:
        """Save the terminal outcome first, then run ``after_save`` (if any), then deliver it
        (:meth:`_terminal`)."""
        terminal = replace(rec, state=state, outcome=dict(outcome), acked=acked)
        problem = record_problem(terminal)
        if problem is not None:  # a bug in this module, never a remote input
            raise AssertionError(f"remote turn {rec.request_id}: {problem}")
        self._store.save(terminal)
        if after_save is not None:
            after_save()
        return await self._terminal(terminal)

    async def _terminal(self, rec: InflightRemote) -> StepOutcome:
        """``posted`` / ``parked``: never fetch the result again (v5 §2). Ack once (re-sent
        until confirmed), and return the saved outcome until the caller settles it. An ack that
        is not confirmed — unreachable, refused with a 409, or answered with a row that is not
        ``acked`` — does not hold back the outcome and stays outstanding. Pinned by
        ``tests/test_executor_remote.py::test_m_ack_answer_lost_still_delivers_posted`` and
        ``tests/test_executor_remote.py::test_unconfirmed_ack_still_delivers_and_stays_owed``."""
        if not rec.acked and await self._ack_confirmed(rec):
            rec = replace(rec, acked=True)
            if not rec.delivered:
                self._store.save(rec)
        if rec.delivered:
            if rec.acked:
                self._store.save(None)
                return Idle()
            return Pending(f"request {rec.request_id} settled; ack not confirmed")
        return self._outcome(rec)

    async def _ack_confirmed(self, rec: InflightRemote) -> bool:
        """Send the ack; ``True`` only when Magickit confirms nothing is left to ack: a row in
        ``acked`` (Magickit's ack of an acked row answers it unchanged), or ``None`` (404, no
        row). Anything else is logged at ERROR and leaves the ack outstanding."""
        try:
            row = await self._requests.ack(rec.request_id)
        except TurnRequestUnreachableError as exc:
            logger.error("remote turn %s: ack not confirmed: %s", rec.request_id, exc)
            return False
        except TurnRequestConflictError as exc:
            logger.error(
                "remote turn %s: ack refused (%s); the ack stays outstanding",
                rec.request_id,
                exc.error,
            )
            return False
        if row is not None and row.status != "acked":
            logger.error(
                "remote turn %s: ack answered with status %s, not acked; the ack stays outstanding",
                rec.request_id,
                row.status,
            )
            return False
        return True

    @staticmethod
    def _outcome(rec: InflightRemote) -> Posted | RemotePark:
        # The form was checked by record_problem (on load, and in _finish before the save).
        out = rec.outcome
        assert out is not None
        if rec.state == "posted":
            return Posted(
                request_id=rec.request_id,
                msg_id=out["msg_id"],
                body=out["body"],
                result=out["result"],
                replayed=out["replayed"],
            )
        return RemotePark(
            request_id=rec.request_id,
            code=out["code"],
            reason=out["reason"],
            body=out["body"],
        )


__all__ = [
    "IDEMPOTENCY_PREFIX",
    "INFLIGHT_FILENAME",
    "INFLIGHT_VERSION_MULTI",
    "REMOTE_STATES",
    "REQUEST_ID_CONFLICT",
    "TERMINAL_STATES",
    "Idle",
    "InflightEntry",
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
    "instance_id_problem",
    "new_request_id",
    "record_problem",
    "result_problem",
]
