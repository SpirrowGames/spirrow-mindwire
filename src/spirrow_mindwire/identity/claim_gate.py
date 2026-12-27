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

**Not wired yet (gate #759 round 2 obj 5).** The heartbeat and the notice helpers
(:meth:`IdentityClaimGate.heartbeat`, :meth:`IdentityClaimGate.notice_once`,
:func:`release_notice`) are standalone capabilities with no conductor caller: the conductor does
not keep the successful request, sends no heartbeat, and posts no notice, and there is no
resolved-thread fallback yet. Their tests exercise the helpers directly, not conductor delivery.
The production builder (``loop_runner.build_identity_claim_gate``) returns ``None`` whatever the
switch says, so none of this runs in production. Delivery, its reader surface and its fallback
are designed with the lifecycle integration.
"""

from __future__ import annotations

import json
import logging
import os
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
        tmp = self._dir / f"{_TMP_PREFIX}{secrets.token_hex(8)}"
        flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0)
        flags |= getattr(os, "O_NOFOLLOW", 0)
        data = json.dumps(record.to_json(), sort_keys=True).encode()
        try:
            fd = os.open(tmp, flags, 0o600)
            try:
                _write_all(fd, data)
                os.fsync(fd)
            finally:
                os.close(fd)
            self._replace(tmp, final)
            guard.verify_file(final)
            self._sync_dir(self._dir)
        except ClaimStoreRefused:
            tmp.unlink(missing_ok=True)
            raise
        except Exception as exc:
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

    @property
    def may_spawn(self) -> bool:
        return self.verdict == "spawn"


def _write_all(fd: int, data: bytes) -> None:
    """Write every byte of ``data`` or raise; a zero-progress write is a failure (gate #759
    obj 6). Pinned by ``tests/test_identity_claim_gate.py::test_short_write_is_completed``."""
    view = memoryview(data)
    while view:
        n = os.write(fd, view)
        if n <= 0:
            raise OSError("no progress writing the claim request")
        view = view[n:]


#: Notice de-duplication shared by every gate in this process (gate #759 obj 10), keyed on the
#: unique ``request_id`` only (round 2 advisory).
_NOTICED: set[str] = set()

_REFUSING_STATES = frozenset({"refused", "released", "released_by_human"})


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
            return ClaimDecision("refused", record, f"state={state}")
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
        """Send the heartbeat for a spawned request. ``claim_id`` is read from the store."""
        if not self._enabled:
            return False
        try:
            stored = self._store.load(request.request_id)
        except ClaimStoreRefused:
            return False
        if stored is None or stored.phase is not Phase.SPAWNED or not stored.claim_id:
            return False
        try:
            raw = await self._call(TOOL_HEARTBEAT, {"claim_id": stored.claim_id})
        except Exception as exc:
            log.warning("identity claim: heartbeat failed (%s)", type(exc).__name__)
            return False
        # Only the single-key ``{"ok": true}`` dict is a success (gate #759 round 3 obj 1, fix_cut):
        # any extra key (``state``, ``error`` of any value) or a non-``True`` ``ok`` is not.
        # Pinned by ``tests/test_identity_claim_gate.py::test_heartbeat_rejection_is_false``.
        return isinstance(raw, dict) and raw.keys() == {"ok"} and raw["ok"] is True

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
