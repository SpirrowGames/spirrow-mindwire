"""Identity exclusive claim, mindwire side (T48-identity-exclusive-claim, design v6 msg-13874
and its go; Magickit side SpirrowGames/spirrow-magickit#224).

Before a turn is spawned the conductor takes the Magickit claim on ``(project, identity_key)``
(ADR-2026-05-29-11 normalisation via :func:`~.normalize.normalize_identity_key`). Everything here
sits behind ``identity_claim_enabled``, which defaults to off: off means no claim tool is ever
called (pinned by ``tests/test_identity_claim_gate.py::test_disabled_calls_nothing``).

What this module does and does not do (design v6):

* A fresh ``request_id`` is made for every spawn attempt and written to :class:`IdentityClaimStore`
  as ``phase=pending`` **before** ``identity_claim`` is sent. ``lookup`` is never used (a
  NULL-principal row answers ``owner_unknown`` to it). This increment has **no automatic resend**
  (gate #759 round 2 obj 4, fix_cut): a row whose answer was lost stays ``pending`` for a person
  to reconcile on the Magickit host. Pinned by
  ``::test_lost_answer_stays_pending_and_is_not_resent``.
* ``state=active`` is the only answer that may lead to a spawn, and only after the row was
  rewritten to ``phase=spawned``; if that write fails, the caller gets ``refused`` and must not
  spawn. An answer carrying an ``error`` or ``ok`` other than ``True`` never spawns, even with
  ``state=active`` (gate #759 round 2 obj 2). Pinned by
  ``::test_error_bearing_active_answer_does_not_spawn`` and ``::test_failed_spawned_write_refuses``.
* ``refused`` / ``released*`` / ``request_id_mismatch`` settle the row (``phase=settled``) so it
  is closed (go advisory 1). Pinned by ``::test_refusals_settle_the_row``.
* No answer, a missing tool, or any other error → no spawn (fail closed). Pinned by
  ``::test_tool_error_does_not_spawn``.
* mindwire never calls ``identity_release``: a tailnet caller has no principal, so Magickit
  refuses it (``owner_unknown``). Release is done by a person on the Magickit host with
  ``python -m magickit.identity_claim.recover``. Pinned by ``::test_release_is_never_called``.
* :meth:`IdentityClaimGate.heartbeat` reads ``claim_id`` from the owner-only store, so it is not
  in a notice, a log line or a ``repr``. Pinned by ``::test_notice_carries_no_identifiers`` and
  ``::test_claim_id_absent_from_repr_and_logs``.

**Heartbeat wiring (T48 C1).** With an enabled gate the conductor starts one
:class:`HeartbeatSupervisor` per held claim after a successful spawn, cancels the rounds on a
confirmed loss (``Conductor._on_heartbeat_done``), and stops and awaits every supervisor at
both run ends (``tests/test_conductor_heartbeat_wiring.py``). **Not wired yet:** the notice
helpers (:meth:`IdentityClaimGate.notice_once`, :func:`release_notice`) have no resolved-thread
fallback, and nothing calls ``identity_release`` (C2). The production builder
(``loop_runner.build_identity_claim_gate``) returns ``None`` whatever the switch says, so none of
this runs in production.
"""

from __future__ import annotations

import asyncio
import json
import logging
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from pathlib import Path
from typing import Any, Literal

from spirrow_mindwire.conductor.session_claim_store import (
    AccessGuard,
    ClaimStoreRefused,
    _replace_durably,
    _sync_dir,
    create_owner_only_temp,
    default_guard,
)
from spirrow_mindwire.identity.normalize import normalize_identity_key

log = logging.getLogger(__name__)

#: ``<state-dir>/identity-claim/requests/<request_id>.json``.
REQUESTS_RELATIVE = Path("identity-claim") / "requests"
_SUFFIX = ".json"
_TMP_PREFIX = ".tmp-"

#: The Magickit tool names (spirrow-magickit#224).
TOOL_CLAIM = "identity_claim"
TOOL_HEARTBEAT = "identity_heartbeat"

#: The recover command a person runs on the Magickit host.
RECOVER_LIST_COMMAND = "python -m magickit.identity_claim.recover --list"


class Phase(StrEnum):
    PENDING = "pending"
    SPAWNED = "spawned"
    SETTLED = "settled"


class NoticeKind(StrEnum):
    """Which release notice a held claim gets (design v6, Obj-5-2)."""

    NOT_STARTED = "not_started"
    EXIT_CONFIRMED = "exit_confirmed"
    EXIT_UNCONFIRMED = "exit_unconfirmed"


class NotStartedProof(StrEnum):
    """Why a held claim is known to have started nothing (T48 v7.1, Einstein msg-14215 obj 1).

    Only these two events prove that no process exists under the claim: the session board
    refused the declare, or the first spawn attempt raised ``SpawnRefusedBeforeStart``. A claim
    that merely has no ``SessionHandle`` carries no proof."""

    BOARD_REFUSED = "board_refused"
    REFUSED_BEFORE_START = "refused_before_start"


@dataclass
class HeldClaim:
    """A claim taken in this run, kept until the run ends (increment A1). ``not_started`` is set
    only from one of the :class:`NotStartedProof` events; it is never inferred."""

    decision: ClaimDecision
    not_started: NotStartedProof | None = None


def held_notice_kind(
    *, not_started: NotStartedProof | None, exit_confirmed: bool | None
) -> NoticeKind:
    """The end-of-run notice for one held claim. Pure.

    ``NOT_STARTED`` only with a recorded proof; ``EXIT_CONFIRMED`` only when the adapter's
    ``exit_confirmed`` is exactly ``True``; everything else, including no session and no proof,
    is ``EXIT_UNCONFIRMED``. Pinned by
    ``tests/test_identity_claim_gate.py::test_held_notice_kind_boundaries``."""
    if not_started is not None:
        return NoticeKind.NOT_STARTED
    if exit_confirmed is True:
        return NoticeKind.EXIT_CONFIRMED
    return NoticeKind.EXIT_UNCONFIRMED


@dataclass(frozen=True)
class ClaimRequest:
    """One spawn attempt's claim request. ``claim_id`` is ``None`` until Magickit answered
    ``state=active``. ``repr`` never shows ``request_id`` or ``claim_id``."""

    request_id: str
    project: str
    identity_key: str
    thread_id: str
    executor: str
    phase: Phase = Phase.PENDING
    claim_id: str | None = None
    # The identity as given, which is what Magickit's ``identity_claim`` takes and normalises
    # itself (spirrow-magickit T-T48-stage1 msg-2371 / msg-2373 §2). Empty only for a row
    # written before this field existed; for such a row ``identity_key`` stands in for it.
    identity: str = ""

    def __repr__(self) -> str:
        return (
            f"ClaimRequest(project={self.project!r}, identity_key={self.identity_key!r}, "
            f"thread_id={self.thread_id!r}, executor={self.executor!r}, phase={self.phase.value})"
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "project": self.project,
            "identity_key": self.identity_key,
            "thread_id": self.thread_id,
            "executor": self.executor,
            "phase": self.phase.value,
            "claim_id": self.claim_id,
            "identity": self.identity,
        }

    @classmethod
    def from_json(cls, raw: Any) -> ClaimRequest:
        if not isinstance(raw, dict):
            raise ValueError("not an object")
        claim_id = raw.get("claim_id")
        return cls(
            request_id=str(raw["request_id"]),
            project=str(raw["project"]),
            identity_key=str(raw["identity_key"]),
            thread_id=str(raw["thread_id"]),
            executor=str(raw["executor"]),
            phase=Phase(raw["phase"]),
            claim_id=None if claim_id is None else str(claim_id),
            identity=str(raw.get("identity") or ""),
        )

    def tool_args(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "project": self.project,
            "identity": self.identity or self.identity_key,
            "thread_id": self.thread_id,
            "executor": self.executor,
        }


class IdentityClaimStore:
    """Owner-only, durable request records, using the same access guard and durable rename as
    :class:`~spirrow_mindwire.conductor.session_claim_store.ClaimStore`."""

    def __init__(
        self,
        state_dir: Path,
        *,
        guard: AccessGuard | None = None,
        sync_dir: Callable[[Path], None] = _sync_dir,
        replace_file: Callable[[Path, Path], None] = _replace_durably,
    ) -> None:
        self._dir = Path(state_dir) / REQUESTS_RELATIVE
        self._guard_value = guard
        self._sync_dir = sync_dir
        self._replace = replace_file

    @property
    def directory(self) -> Path:
        return self._dir

    def _guard(self) -> AccessGuard:
        if self._guard_value is None:
            try:
                self._guard_value = default_guard()
            except Exception as exc:
                raise ClaimStoreRefused("owner-only access cannot be checked here") from exc
        return self._guard_value

    def _path(self, request_id: str) -> Path:
        if (
            not request_id
            or any(c in request_id for c in "/\\:.")
            or request_id.strip() != (request_id)
        ):
            raise ClaimStoreRefused("not a request id")
        return self._dir / f"{request_id}{_SUFFIX}"

    def write(self, record: ClaimRequest) -> None:
        """Write ``record`` atomically and durably under verified owner-only access, or raise
        :class:`ClaimStoreRefused` (never with an identifier in its text)."""
        guard = self._guard()
        final = self._path(record.request_id)
        try:
            guard.secure_dir(self._dir)
        except ClaimStoreRefused:
            raise
        except Exception as exc:
            raise ClaimStoreRefused("could not prepare the identity-claim store") from exc
        tmp: Path | None = None
        data = json.dumps(record.to_json(), sort_keys=True).encode()
        try:
            tmp = create_owner_only_temp(self._dir, _TMP_PREFIX, data)
            self._replace(tmp, final)
            guard.verify_file(final)
            self._sync_dir(self._dir)
        except ClaimStoreRefused:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            raise
        except Exception as exc:
            if tmp is not None:
                tmp.unlink(missing_ok=True)
            raise ClaimStoreRefused(f"claim request not written ({type(exc).__name__})") from None

    def load(self, request_id: str) -> ClaimRequest | None:
        path = self._path(request_id)
        if not path.exists():
            return None
        return self._read(path)

    def _read(self, path: Path) -> ClaimRequest:
        guard = self._guard()
        guard.verify_dir(self._dir)
        guard.verify_file(path)
        try:
            return ClaimRequest.from_json(json.loads(path.read_text(encoding="utf-8")))
        except Exception:
            raise ClaimStoreRefused("unreadable claim request record") from None

    def records(self) -> list[ClaimRequest]:
        if not self._dir.is_dir():
            return []
        out: list[ClaimRequest] = []
        for path in sorted(self._dir.glob(f"*{_SUFFIX}")):
            if path.name.startswith(_TMP_PREFIX):
                continue
            out.append(self._read(path))
        return out

    def pending(self) -> list[ClaimRequest]:
        """Rows whose claim answer was never recorded; a person reconciles them (no automatic
        resend)."""
        return [r for r in self.records() if r.phase is Phase.PENDING]


ToolCall = Callable[[str, dict[str, Any]], Awaitable[Any]]

Verdict = Literal["spawn", "refused", "unknown"]


@dataclass(frozen=True)
class ClaimDecision:
    """``spawn`` is the only verdict that permits a spawn. ``unknown`` means the answer was lost:
    the row stays ``pending`` for a person to reconcile (no automatic resend)."""

    verdict: Verdict
    request: ClaimRequest | None
    reason: str = ""
    #: The holder of the claim that refused this request, from Magickit's refused answer
    #: ``holder.thread_id`` / ``holder.executor`` (spirrow-magickit ``bcc5a185``
    #: ``tools.py:221-236``; T48-OPEN-1). ``None`` when the answer carried no usable holder.
    #: Shown in the refused notice only, never logged. Pinned by
    #: ``tests/test_identity_claim_gate.py::test_refused_answer_carries_holder``.
    holder_thread_id: str | None = None
    holder_executor: str | None = None
    #: ``True`` only when Magickit said ``outcome == "replayed"``: a replayed answer carries no
    #: holder (``tools.py:40-41``), so the notice can say why the holder is missing.
    replayed: bool = False

    @property
    def may_spawn(self) -> bool:
        return self.verdict == "spawn"


def _holder_fields(raw: Any) -> tuple[str | None, str | None]:
    """``(holder.thread_id, holder.executor)`` from a refused answer; a missing, empty or
    non-string value is ``None``. Pure."""
    holder = raw.get("holder") if isinstance(raw, dict) else None
    if not isinstance(holder, dict):
        return None, None

    def one(key: str) -> str | None:
        value = holder.get(key)
        return value if isinstance(value, str) and value.strip() else None

    return one("thread_id"), one("executor")


#: Notice de-duplication shared by every gate in this process (gate #759 obj 10), keyed on the
#: unique ``request_id`` only (round 2 advisory).
_NOTICED: set[str] = set()

_REFUSING_STATES = frozenset({"refused", "released", "released_by_human"})


#: The ``identity_heartbeat`` error codes Magickit returns (spirrow-magickit ``bcc5a185``,
#: ``src/magickit/identity_claim/tools.py:277-294``). Only these reach a log line; any other value
#: is logged as :data:`HEARTBEAT_BAD_ANSWER` (T48 B, Einstein msg-15612 advisory 4).
HEARTBEAT_ERROR_CODES = frozenset({"stale", "owner_unknown", "not_owner", "not_found"})
HEARTBEAT_BAD_ANSWER = "bad_answer"


#: The codes that mean the claim is confirmed lost (T48 increment C1; design v3 §2). Every
#: Magickit heartbeat error code is one of them; only a transport failure or ``bad_answer`` is a
#: temporary failure. Pinned by
#: ``tests/test_identity_claim_gate.py::test_heartbeat_check_classifies``.
HEARTBEAT_LOSS_CODES = HEARTBEAT_ERROR_CODES

#: Seconds between the end of one heartbeat call and the start of the next (T48 design v1 §2,
#: kept in v3). Heartbeats run one at a time.
HEARTBEAT_INTERVAL_S = 60.0


class IdentityClaimLost(Exception):  # noqa: N818 - the name states the event, not a fault
    """Raised by ``Conductor.run`` when a heartbeat confirmed the identity claim is lost mid-run
    (T48 C1, design v3 §2): the rounds were cancelled through the run's own cancel path, and
    the raised end then runs as for any other error. The message carries no request id.
    Pinned by tests/test_conductor_heartbeat_wiring.py::test_lost_mid_run_cancels_rounds."""

    def __init__(self, request_id: str) -> None:
        super().__init__("identity claim lost during the run (heartbeat: confirmed loss)")
        self.request_id = request_id


class HeartbeatOutcome(StrEnum):
    """One heartbeat's result (T48 increment C1)."""

    ALIVE = "alive"
    TRANSIENT = "transient"
    LOST = "lost"
    NOT_HELD = "not_held"


def heartbeat_succeeded(raw: Any) -> bool:
    """Whether an ``identity_heartbeat`` answer is a success. Pure.

    Magickit's success answer is ``{"ok": true, "state": "active", "last_heartbeat_at": ...}``
    (spirrow-magickit ``bcc5a185`` ``tools.py:286-288``; T48 B0 msg-15610 item 2). Success needs
    ``ok is True``, ``state == "active"`` and no ``error`` key; anything else is not. Pinned by
    ``tests/test_identity_claim_gate.py::test_heartbeat_real_success_shape_is_true`` and
    ``::test_heartbeat_rejection_is_false``."""
    return (
        isinstance(raw, dict)
        and raw.get("ok") is True
        and raw.get("state") == "active"
        and "error" not in raw
    )


def heartbeat_error_code(raw: Any) -> str:
    """The code a refused heartbeat is logged with: a known Magickit code, else ``bad_answer``.
    The ``message`` text and any other value never reach the log. Pinned by
    ``tests/test_identity_claim_gate.py::test_heartbeat_unknown_error_logs_bad_answer_only``."""
    error = raw.get("error") if isinstance(raw, dict) else None
    if isinstance(error, str) and error in HEARTBEAT_ERROR_CODES:
        return error
    return HEARTBEAT_BAD_ANSWER


class IdentityClaimGate:
    """Takes the claim before a spawn. ``call_tool`` is the Magickit MCP caller."""

    def __init__(
        self,
        *,
        enabled: bool,
        store: IdentityClaimStore,
        call_tool: ToolCall,
        new_request_id: Callable[[], str] = lambda: secrets.token_hex(16),
    ) -> None:
        self._enabled = enabled
        self._store = store
        self._call = call_tool
        self._new_id = new_request_id
        self._noticed = _NOTICED

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def acquire(
        self, *, project: str, identity: str, thread_id: str, executor: str
    ) -> ClaimDecision:
        if not self._enabled:
            return ClaimDecision("spawn", None, "identity claim disabled")
        record = ClaimRequest(
            request_id=self._new_id(),
            project=project,
            identity_key=normalize_identity_key(identity),
            identity=identity,
            thread_id=thread_id,
            executor=executor,
        )
        try:
            self._store.write(record)
        except ClaimStoreRefused as exc:
            return ClaimDecision("refused", None, f"claim store refused: {exc}")
        return await self._send(record)

    async def _send(self, record: ClaimRequest) -> ClaimDecision:
        try:
            raw = await self._call(TOOL_CLAIM, record.tool_args())
        except Exception as exc:
            # The exception type cannot prove Magickit took no claim (gate #759 obj 7): no spawn,
            # and the row stays pending. Only an explicit terminal answer settles it.
            return ClaimDecision("unknown", record, f"identity_claim failed ({type(exc).__name__})")
        state = raw.get("state") if isinstance(raw, dict) else None
        if not isinstance(state, str):
            state = None
        error = raw.get("error") if isinstance(raw, dict) else None
        if error == "request_id_mismatch":
            self._settle(record)
            return ClaimDecision("refused", record, "request_id_mismatch")
        if state in _REFUSING_STATES:
            self._settle(record)
            holder_thread, holder_executor = _holder_fields(raw)
            return ClaimDecision(
                "refused",
                record,
                f"state={state}",
                holder_thread_id=holder_thread,
                holder_executor=holder_executor,
                replayed=isinstance(raw, dict) and raw.get("outcome") == "replayed",
            )
        claim_id = raw.get("claim_id") if isinstance(raw, dict) else None
        if error is not None or (isinstance(raw, dict) and raw.get("ok", True) is not True):
            # An error-bearing or ok!=True answer is contradictory: no spawn, row stays pending
            # (gate #759 round 2 obj 2). Pinned by
            # tests/test_identity_claim_gate.py::test_error_bearing_active_answer_does_not_spawn.
            return ClaimDecision("unknown", record, "error-bearing identity_claim answer")
        if state == "active" and isinstance(claim_id, str) and claim_id:
            spawned = replace(record, phase=Phase.SPAWNED, claim_id=claim_id)
            try:
                self._store.write(spawned)
            except ClaimStoreRefused as exc:
                return ClaimDecision("refused", record, f"spawned not recorded: {exc}")
            return ClaimDecision("spawn", spawned)
        return ClaimDecision("unknown", record, "unrecognised identity_claim answer")

    def _settle(self, record: ClaimRequest) -> None:
        try:
            self._store.write(replace(record, phase=Phase.SETTLED))
        except ClaimStoreRefused:
            # A settled write that fails leaves the row pending, for a person to reconcile.
            log.warning("identity claim: could not settle a request row")

    async def heartbeat(self, request: ClaimRequest) -> bool:
        """Send the heartbeat for a spawned request; ``True`` only for a success answer.
        ``claim_id`` is read from the store. See :meth:`heartbeat_check` for the outcome."""
        return await self.heartbeat_check(request) is HeartbeatOutcome.ALIVE

    async def heartbeat_check(self, request: ClaimRequest) -> HeartbeatOutcome:
        """Send one heartbeat and classify the answer (T48 increment C1, design v3 §2).

        ``claim_id`` is read from the owner-only store. A disabled gate, or a row that is missing
        or not ``spawned``, is ``NOT_HELD`` and sends nothing. A store read refusal, a transport
        failure, or an unrecognised answer is ``TRANSIENT`` and logged as a warning. ``stale`` /
        ``not_owner`` / ``not_found`` / ``owner_unknown`` are ``LOST``: ``owner_unknown`` counts
        as confirmed loss because Magickit explicitly refused to confirm ownership (T48 v2 §2).
        Pinned by ``tests/test_identity_claim_gate.py::test_heartbeat_check_classifies``."""
        if not self._enabled:
            return HeartbeatOutcome.NOT_HELD
        try:
            stored = self._store.load(request.request_id)
        except ClaimStoreRefused:
            log.warning("identity claim: heartbeat skipped (claim store refused)")
            return HeartbeatOutcome.TRANSIENT
        if stored is None or stored.phase is not Phase.SPAWNED or not stored.claim_id:
            return HeartbeatOutcome.NOT_HELD
        try:
            raw = await self._call(TOOL_HEARTBEAT, {"claim_id": stored.claim_id})
        except Exception as exc:
            log.warning("identity claim: heartbeat failed (%s)", type(exc).__name__)
            return HeartbeatOutcome.TRANSIENT
        if heartbeat_succeeded(raw):
            return HeartbeatOutcome.ALIVE
        code = heartbeat_error_code(raw)
        log.warning("identity claim: heartbeat refused (%s)", code)
        return HeartbeatOutcome.LOST if code in HEARTBEAT_LOSS_CODES else HeartbeatOutcome.TRANSIENT

    def notice_once(self, request: ClaimRequest, kind: NoticeKind) -> str | None:
        """The notice text the first time for this request in this process, else ``None``.
        No-duplicate holds within one process only (go msg-13873 advisory 4)."""
        key = request.request_id
        if key in self._noticed:
            return None
        self._noticed.add(key)
        return release_notice(request, kind)


def release_notice(request: ClaimRequest, kind: NoticeKind) -> str:
    """The held-claim notice for a person. Carries no ``claim_id`` and no ``request_id``."""
    who = (
        f"project={request.project} identity={request.identity_key} "
        f"thread={request.thread_id} executor={request.executor}"
    )
    caveat = (
        "heartbeat は Conductor がターンを追っている間の印で、executor 本体の生死は示しません。"
    )
    if kind is NoticeKind.EXIT_UNCONFIRMED:
        return (
            f"identity claim を保持しています(終了未確認): {who}\n"
            "調査が要ります。実行全体が止まったことを確かめるまで解放しないでください。\n"
            f"{caveat}"
        )
    label = "未起動" if kind is NoticeKind.NOT_STARTED else "終了確認済み"
    return (
        f"identity claim を保持しています({label}・解放待ち): {who}\n"
        f"Magickit ホストで `{RECOVER_LIST_COMMAND}` を実行し、上の project・identity・thread・"
        "executor の行を確かめてから解放してください。\n"
        f"{caveat}"
    )


Sleep = Callable[[float], Awaitable[Any]]


async def run_heartbeat_loop(
    gate: IdentityClaimGate,
    request: ClaimRequest,
    *,
    interval: float = HEARTBEAT_INTERVAL_S,
    sleep: Sleep = asyncio.sleep,
    stop: asyncio.Event | None = None,
) -> HeartbeatOutcome:
    """Send heartbeats one at a time until the claim is lost or not held, and return that outcome.

    ``stop`` is the supervisor's explicit stop signal. It is checked before each interval, before
    each heartbeat and after each answer; once it is set the loop ends as cancelled and sends
    nothing more, even when the RPC turned its cancellation into an ordinary exception (which
    :meth:`IdentityClaimGate.heartbeat_check` classifies as ``TRANSIENT``). Pinned by
    ``tests/test_identity_claim_gate.py::test_supervisor_stop_ends_loop_when_rpc_swallows_cancel``
    (PR #812 gate round 2 Obj 1).

    Each call starts ``interval`` seconds after the previous one ended. ``TRANSIENT`` keeps the
    loop going (the turn continues; the warning is logged by :meth:`IdentityClaimGate.
    heartbeat_check`). The loop never cancels the turn itself: it returns ``LOST``, and the
    conductor's done callback (``Conductor._on_heartbeat_done``) cancels the rounds (design v2
    §2, kept in v3), so it never waits on itself. Pinned by
    ``tests/test_identity_claim_gate.py::test_heartbeat_loop_continues_on_transient_and_returns_lost``
    and ``::test_heartbeat_loop_waits_interval_between_calls``."""

    def _stopping() -> bool:
        return stop is not None and stop.is_set()

    while True:
        if _stopping():
            raise asyncio.CancelledError
        await sleep(interval)
        if _stopping():
            raise asyncio.CancelledError
        outcome = await gate.heartbeat_check(request)
        if _stopping():
            raise asyncio.CancelledError
        if outcome in (HeartbeatOutcome.LOST, HeartbeatOutcome.NOT_HELD):
            return outcome


class HeartbeatSupervisor:
    """Runs :func:`run_heartbeat_loop` as a task for one held claim (T48 increment C1).

    :meth:`stop` cancels the loop and waits for it to finish before it returns, so a caller that
    releases the claim after :meth:`stop` never has a heartbeat running locally at the same time;
    a heartbeat answer that arrives after :meth:`stop` is dropped with the cancelled task. The
    guarantee covers local tasks only: an RPC already sent may still complete on the Magickit
    side, which cannot revive a released claim (Magickit ``store.heartbeat`` touches
    ``state='active'`` rows only, T48 v2 §2). Pinned by
    ``tests/test_identity_claim_gate.py::test_supervisor_stop_waits_for_in_flight_heartbeat`` and
    ``::test_supervisor_reports_lost_without_stop``."""

    def __init__(
        self,
        gate: IdentityClaimGate,
        request: ClaimRequest,
        *,
        interval: float = HEARTBEAT_INTERVAL_S,
        sleep: Sleep = asyncio.sleep,
    ) -> None:
        self._gate = gate
        self._request = request
        self._interval = interval
        self._sleep = sleep
        self._task: asyncio.Task[HeartbeatOutcome] | None = None
        self._stop = asyncio.Event()

    def start(self) -> asyncio.Task[HeartbeatOutcome]:
        """Start the loop once; the returned task finishes only on ``LOST`` / ``NOT_HELD``."""
        if self._task is None:
            self._task = asyncio.create_task(
                run_heartbeat_loop(
                    self._gate,
                    self._request,
                    interval=self._interval,
                    sleep=self._sleep,
                    stop=self._stop,
                )
            )
        return self._task

    async def stop(self) -> HeartbeatOutcome | None:
        """Cancel the loop and wait for it to end. Returns the loop's own outcome when it had
        already ended by itself, else ``None``.

        A cancel of the caller while it waits is not forwarded into the loop's task and is not
        swallowed: the task is still drained to its end, then ``CancelledError`` is raised.
        The loop is also given the explicit stop signal, so it sends no further heartbeat when
        the RPC in flight answers its cancel with an ordinary exception. Pinned by
        ``tests/test_identity_claim_gate.py::test_supervisor_stop_propagates_caller_cancel`` and
        ``::test_supervisor_stop_ends_loop_when_rpc_swallows_cancel``."""
        task = self._task
        if task is None:
            return None
        if not task.done():
            # The stop signal first: the loop then ends even if the RPC in flight turns the
            # cancel into an ordinary exception (PR #812 gate round 2 Obj 1).
            self._stop.set()
            task.cancel()
        caller_cancelled = False
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                caller_cancelled = True
        if caller_cancelled:
            raise asyncio.CancelledError
        if task.cancelled():
            return None
        return task.result()
