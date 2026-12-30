"""The executor's one boundary to Magickit (ADR-2026-10-09-23 D6, D11, D12; unit 4b).

Everything the executor tick exchanges with Magickit goes through :class:`ExecutorPort`:
publishing the dynamic report, reporting a version switch to ``deploy_history``, and taking,
claiming, rejecting and completing a turn request. Unit 4b ships no implementation that calls
the real Magickit API: the request API's current shape was read only in a local clone not
confirmed against Magickit's ``main`` (thread T-adr23-unit4-..., Bohr msg-10850 §2), and the
idempotent create / tombstone withdraw / status / ack contract that unit 4c needs is not in
Magickit yet. The tests drive this port with a fake; the real adapter comes with that dependency.

What the executor never does through this port: post into a chatroom thread. The turn's reply
is returned as the request's result and the Conductor posts it (design v1 §4), so no chatroom
credential is needed on an executor.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any, Protocol

from .executor_report import ExecutorReport


@dataclass(frozen=True)
class TurnRequest:
    """A turn the Conductor asked a remote executor to run. ``tag`` is the ``executor/v*`` tag
    the request was made for (D11: "依頼にはタグ名を載せ")."""

    request_id: str
    thread_id: str
    project: str
    role: str
    tag: str
    handoff_msg_id: str
    payload: Mapping[str, Any] = field(default_factory=dict)
    # The thread branch the Conductor resolved, and the §7 (e) record it holds for the thread
    # (ADR-2026-10-09-23 §2.2). ``stranded_*`` are ``None`` when nothing is stranded.
    branch: str | None = None
    branch_overridden: bool = False
    stranded_sha: str | None = None
    stranded_on: str | None = None


@dataclass(frozen=True)
class TurnResult:
    """What the executor returns after running a claimed turn (body, git outcome, stranded_*).

    ``stranded_*`` set means "keep (or make) this record"; ``None`` alone never clears one. The
    Conductor clears the record only on ``git["stranded_cleared"] is True``, which the executor
    sets once it has seen the remote thread branch contain the request's ``stranded_sha``
    (named in ``git["stranded_cleared_sha"]``, §7 (e)) and the turn returned no new stranded
    record; a new record in ``stranded_*`` replaces the old one instead
    (``tests/test_executor_turn_runner.py::test_recovery_then_new_stranded_commit_does_not_clear``).
    """

    request_id: str
    ok: bool
    body: str
    git: Mapping[str, Any] = field(default_factory=dict)
    stranded_sha: str | None = None
    stranded_on: str | None = None
    error: str | None = None


@dataclass(frozen=True)
class ClaimGrant:
    """What a successful claim hands the executor: the request id and the claim token Magickit
    issued with it (ruling D, msg-12782; spirrow-magickit #199).

    The token is a secret: it lives only in this object, in the memory of the one executor tick
    process that claimed the request (condition 10, msg-13358), and is never persisted, logged or
    put into a result. ``repr`` leaves it out
    (``tests/test_executor_tick.py::test_claim_grant_repr_hides_the_token``). Whether the token
    is usable is decided by :func:`usable_claim_token`, not here, so a malformed claim answer can
    still be represented and refused.
    """

    request_id: str
    claim_token: object = field(repr=False)


def usable_claim_token(grant: ClaimGrant) -> str | None:
    """The token if it is a non-empty ``str``; ``None`` for a missing, empty or non-``str`` one
    (Obj-33-3: such a claim starts nothing and sends neither heartbeat nor complete; pinned by
    ``tests/test_executor_tick.py::test_unusable_claim_token_starts_nothing``)."""
    token = grant.claim_token
    if isinstance(token, str) and token:
        return token
    return None


class ExecutorPort(Protocol):
    def publish_report(self, report: ExecutorReport) -> None:
        """Replace this executor's whole dynamic report (§7 (a))."""

    def report_switch(self, *, executor: str, from_version: str | None, to_version: str) -> None:
        """Record in ``deploy_history`` that this executor switched versions (D12)."""

    def next_request(self, executor: str) -> TurnRequest | None:
        """The oldest pending request addressed to ``executor``, or ``None``."""

    def claim(self, request_id: str, executor: str) -> ClaimGrant | None:
        """Atomically take a pending request. ``None`` means it was withdrawn or taken."""

    def reject(self, request_id: str, executor: str, reason: str) -> None:
        """Refuse a request *before* claiming it — a pre-claim failure (D5) the Conductor may
        route to another executor. The executor never parks a thread (§2.1 D11)."""

    def heartbeat(self, request_id: str, executor: str, claim_token: str) -> bool:
        """Keep a claimed request alive, with the claim's token. ``False`` means Magickit refused
        it (409 / 422); the tick then sends no further heartbeat for that run."""

    def complete(self, result: TurnResult, claim_token: str, *, executor: str) -> bool:
        """Return the result of a claimed request, with the claim's token. ``False`` means Magickit
        refused it (409 / 422); the tick never re-sends (msg-13354 §3)."""
