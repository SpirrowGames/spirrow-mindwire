"""Sort one open thread's head into the class magickit would answer for it (pure, no I/O).

T-done-disposition-auto-close, boundary 6 (Bohr msg-8455 §2 6-1 / 6-2). **magickit is the
authority** on whether a thread may be closed under carve-out (4) ``settled_disposition``
(``magickit/mcp/settled_disposition.py`` + ``chatroom._enforce_close_policies``). Everything
here is a *prediction* of that answer, made on the same structured fields, in the same order, and
named after magickit's own ``details.reason`` codes, so that a dry-run table can be read against
what an enabled run would get back. Where the two disagree, magickit wins: an enabled close that
the client predicted wrongly is refused by the server and reported as such, never widened.

Order of the checks (magickit's, so the first failing check is the one it would name):

1. a PR-gate ledger thread (owner ``orchestrator`` + tag ``pr-review``) belongs to the
   ``pr_review_sweep`` phase 2, never to this one;
2. the head must store ``disposition.kind == "done"``. A head with no stored disposition is a
   legacy head (posted before the gateway sent one): with ``include_legacy`` it is sorted into
   ``legacy-done`` / ``legacy-blocked`` / ``unclassified`` by the same resolver the conductor
   uses (msg-8172 §4); the server refuses every one of them (``not_done``);
3. the body must resolve to DONE through the conductor's resolver as well (msg-8177 §B: the
   resolver is the necessary condition; the stored field alone is not trusted to mean the body
   says so). A disagreement is ``not-eligible`` / ``body-disagrees``;
4. ``next_participant`` must be null (``names_successor``);
5. a ``gate:naysayer`` thread is ``gate-pending``. magickit runs the gate before the carve-out,
   and the proposer's done is always newer than the naysayer review, so the gate answers
   ``NaysayerReviewStaleError`` (msg-8270 §3, msg-8328 §1);
6. a closer that owns the thread needs no carve-out (``owner_is_author``);
7. only a head posted with the verified role ``proposer`` settles a thread (msg-8185 Obj-5-1);
   any other is ``not-eligible`` with ``<role>-done`` or ``role-unknown`` (msg-8185);
8. the head must be at least ``grace`` old (``grace_pending`` -> ``deferred``);
9. the owner must be a registered identity that is not the human (``owner_missing`` /
   ``owner_human`` / ``owner_unresolved`` / ``owner_lookup_unavailable`` -> ``owner-pending``);
10. an owner the close is delegated for (:data:`SETTLED_CLOSE_DELEGATED_OWNERS`, Fermi) closes
    only when the thread carries no human trace anywhere in its history (``human-trace``). This
    step is mindwire's alone: magickit's carve-out reads structured fields only (msg-8153 §3-2),
    so the body scan lives here (T-settled-closer-includes-fermi-owned-threads, Bohr msg-14402
    §2, Einstein go on v2).

What this cannot predict and so does not try to: whether the closer is configured on the
magickit side (``closer_not_configured``, which is every close today, since
``settled_close.closers`` ships empty) and whether it is registered (``closer_unregistered``).
The report says so next to ``would_close``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Any

from ..conductor.disposition import stop_line_of
from ..conductor.handoff import (
    StopStatus,
    _fenced_line_starts,
    parse_next_token,
    posted_at_of,
)
from ..identity.normalize import normalize_identity_key
from ..value_objects import Role

#: Must equal magickit's ``SETTLED_DISPOSITION_ROLE`` (and Conclair's). A drift is fail-closed:
#: the server refuses (``role_not_eligible``), it never closes more.
SETTLED_DISPOSITION_ROLE = "proposer"
#: magickit ``pr_gate_ledger.PR_GATE_THREAD_OWNER`` / ``PR_GATE_THREAD_TAG``.
PR_GATE_THREAD_OWNER = "orchestrator"
PR_GATE_THREAD_TAG = "pr-review"
#: magickit's default naysayer gate tag.
GATE_TAG = "gate:naysayer"
#: magickit ``HUMAN_IDENTITY_NAMES``.
HUMAN_IDENTITY_NAMES = frozenset({"human"})
HUMAN_ROLE = "human"
#: The role that replaces ``human`` for the human (Takahito msg-8784 §2; T-human-role-registry).
PRODUCT_OWNER_ROLE = "product_owner"
#: The protection key for "do not auto-close a thread the human owns" (T-human-role-registry
#: msg-10148 ② / msg-10150, Einstein go on msg-10150). This is a fail-closed PROTECTION, so the key
#: is deliberately wide: a registered owner counts as the human when any of these holds —
#: its ``allowed_roles`` holds one of :data:`HUMAN_OWNER_ROLES` (the retired ``human`` is kept so
#: the protection does not drop before the store is changed), or its ``independence_class`` is
#: :data:`HUMAN_INDEPENDENCE_CLASS` (so Fermi stays protected once ``human`` is taken off its
#: ``allowed_roles``). The name check (:func:`is_human_name`) runs before any lookup. The
#: embodiment EXCEPTION of ADR-2026-05-29-12 is the opposite direction and keys on the
#: server-resolved identity ``human`` only (msg-10145); do not reuse this set for it.
HUMAN_OWNER_ROLES = frozenset({HUMAN_ROLE, PRODUCT_OWNER_ROLE})
HUMAN_INDEPENDENCE_CLASS = "human"
#: Owners a settled close is delegated for although :func:`is_protected_owner` holds for them
#: (Takahito ruling 2026-12-27, T-settled-closer-includes-fermi-owned-threads msg-14281 §裁定 1).
#: Compared by ADR-11 key. Applied only where the owner's close eligibility is decided
#: (:class:`~.runner.OwnerLookup`), never inside :func:`is_protected_owner` (msg-14402 Obj-1-3).
#: magickit keeps its own copy in ``_settled_identity_refusal``'s owner step; the boundary cases
#: in ``tests/test_settled_close.py`` (``test_delegated_owner_*``) are meant to be the same on both
#: sides. A name on one side only is fail-closed: the other side refuses or does not send.
SETTLED_CLOSE_DELEGATED_OWNERS = ("Fermi",)
#: The addressees of a last ``NEXT:`` that hand a thread to the human side.
HUMAN_SIDE_NEXT_TOKENS = frozenset({"human", "operator", "fermi"})
#: Control lines that leave human work or a human decision behind, wherever they stand.
HUMAN_TRACE_LINE_RE = re.compile(r"^(?:HUMAN-TASK|OPERATOR-TASK|TIER-C):", re.MULTILINE)


class SettledClass(StrEnum):
    """One class per open thread. The values are what the report and the table print."""

    WOULD_CLOSE = "would_close"
    DEFERRED = "deferred"
    GATE_PENDING = "gate-pending"
    OWNER_PENDING = "owner-pending"
    OWNER_CAN_CLOSE = "owner-can-close"
    NOT_ELIGIBLE = "not-eligible"
    LEGACY_DONE = "legacy-done"
    LEGACY_BLOCKED = "legacy-blocked"
    UNCLASSIFIED = "unclassified"
    #: The head is not a done at all (a handoff, a wait, a human ask). Counted, not listed.
    NOT_SETTLED = "not-settled"
    #: A PR-gate ledger: phase 2 of the PR-review sweep owns it. Counted, not listed.
    PR_GATE_LEDGER = "pr-gate-ledger"
    UNREADABLE = "unreadable"
    #: A delegated owner's thread that handed work or a decision to the human side at least
    #: once, or whose history could not be read in full. Never closed automatically.
    HUMAN_TRACE = "human-trace"
    # Outcomes an enabled tick adds after it called close (read back, never inferred).
    CLOSED = "closed"
    HEAD_MOVED = "head-moved"
    REFUSED = "refused"


#: Classes the table lists thread by thread. The rest are only counted.
LISTED_CLASSES = (
    SettledClass.WOULD_CLOSE,
    SettledClass.DEFERRED,
    SettledClass.GATE_PENDING,
    SettledClass.OWNER_PENDING,
    SettledClass.OWNER_CAN_CLOSE,
    SettledClass.NOT_ELIGIBLE,
    SettledClass.LEGACY_DONE,
    SettledClass.LEGACY_BLOCKED,
    SettledClass.UNCLASSIFIED,
    SettledClass.UNREADABLE,
    SettledClass.HUMAN_TRACE,
    SettledClass.CLOSED,
    SettledClass.HEAD_MOVED,
    SettledClass.REFUSED,
)


class OwnerKind(StrEnum):
    """What the identity registry says about a thread's owner (magickit's step 6)."""

    AGENT = "agent"  # registered, without the human role
    HUMAN = "human"  # the human by name, or registered with the human role
    #: registered, protected, but on :data:`SETTLED_CLOSE_DELEGATED_OWNERS` (and no product_owner)
    DELEGATED = "delegated"
    UNRESOLVED = "unresolved"  # not registered: cannot be shown not to be the human
    UNAVAILABLE = "unavailable"  # the lookup did not answer
    MISSING = "missing"  # the thread has no owner


_OWNER_REASON = {
    OwnerKind.HUMAN: "owner_human",
    OwnerKind.UNRESOLVED: "owner_unresolved",
    OwnerKind.UNAVAILABLE: "owner_lookup_unavailable",
    OwnerKind.MISSING: "owner_missing",
}


def is_human_name(owner: str) -> bool:
    return owner in HUMAN_IDENTITY_NAMES or normalize_identity_key(owner) in HUMAN_IDENTITY_NAMES


def is_protected_owner(owner: str, identity: Mapping[str, Any] | None) -> bool:
    """The protection key on its own, pure: ``True`` when the owner must count as the human.

    ``identity`` is the registry record (``None`` before any lookup). This is the single judge
    :class:`~.runner.OwnerLookup` calls and the one the provenance probe of :mod:`.__main__`
    calls (T-settled-close-provenance-probe-log, Bohr msg-11110 D-1). It touches no store and no
    I/O. The record's *shape* checks (not a dict, ``allowed_roles`` not a list) stay in the
    lookup, which answers ``UNAVAILABLE`` for them before this is reached.
    """
    if is_human_name(owner):
        return True
    if identity is None:
        return False
    roles = identity.get("allowed_roles")
    if isinstance(roles, list) and not HUMAN_OWNER_ROLES.isdisjoint(roles):
        return True
    return bool(identity.get("independence_class") == HUMAN_INDEPENDENCE_CLASS)


def is_delegated_owner(owner: str) -> bool:
    """``owner`` is on :data:`SETTLED_CLOSE_DELEGATED_OWNERS`, compared by ADR-11 key."""
    key = normalize_identity_key(owner)
    return bool(key) and any(
        key == normalize_identity_key(d) for d in SETTLED_CLOSE_DELEGATED_OWNERS
    )


def message_has_human_trace(body: Any) -> bool:
    """One message hands work or a decision to the human side, or cannot be read.

    ``True`` for a body that is not a string or is blank (undecidable, fail-closed); for a
    ``HUMAN-TASK:`` / ``OPERATOR-TASK:`` / ``TIER-C:`` line at line start outside a fenced block,
    whatever the last ``NEXT:`` says (``TIER-C-CHECK:`` does not match); and for a last ``NEXT:``
    naming ``human`` / ``operator`` / ``Fermi``. Pinned by
    ``tests/test_settled_close.py::test_message_has_human_trace``.
    """
    if not isinstance(body, str) or not body.strip():
        return True
    fenced = _fenced_line_starts(body)
    if any(m.start() not in fenced for m in HUMAN_TRACE_LINE_RE.finditer(body)):
        return True
    token = parse_next_token(body)
    return token is not None and token.lower() in HUMAN_SIDE_NEXT_TOKENS


def history_has_human_trace(messages: Any, msg_count: Any) -> bool:
    """The whole history carries a human trace, or is not provably complete (fail-closed).

    ``messages`` is ``chatroom_get_thread(mode="full")``'s list; ``msg_count`` the thread's own
    count. A count that is missing, not an int, or different from the number of messages is
    undecidable and answers ``True``. Pinned by
    ``tests/test_settled_close.py::test_history_has_human_trace``.
    """
    if not isinstance(messages, list) or not messages:
        return True
    if isinstance(msg_count, bool) or not isinstance(msg_count, int) or msg_count != len(messages):
        return True
    for message in messages:
        if not isinstance(message, dict) or message_has_human_trace(message.get("content")):
            return True
    return False


@dataclass(frozen=True)
class ThreadHead:
    """One open thread and its newest message, as read this run."""

    project: str
    thread_id: str
    owner: str
    tags: tuple[str, ...]
    #: The newest message, as ``chatroom_get_thread`` returned it.
    head: Mapping[str, Any]
    #: :func:`history_has_human_trace` over the full history. Defaults to ``True`` (fail-closed)
    #: so a head built without reading the history never closes for a delegated owner.
    human_trace: bool = True

    @property
    def head_msg_id(self) -> str:
        value = self.head.get("msg_id")
        return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class Verdict:
    cls: SettledClass
    #: magickit's ``details.reason`` (or ``error_type``) this prediction stands for, or the
    #: sub-kind of a class (``human-done``, ``body-disagrees``, ...). Empty when none applies.
    reason: str = ""
    #: ``deferred`` only: when the grace runs out.
    due_at: datetime | None = None


def parse_timestamp(raw: Any) -> datetime | None:
    """A timezone-aware timestamp, else ``None`` (magickit's ``parse_timestamp``)."""
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        value = datetime.fromisoformat(text)
    except ValueError:
        return None
    return value if value.tzinfo is not None else None


def _legacy(head: ThreadHead, roster: Mapping[str, Role], include_legacy: bool) -> Verdict:
    body = head.head.get("content")
    nxt = head.head.get("next_participant")
    stop = stop_line_of(
        body if isinstance(body, str) else "",
        roster,
        next_participant=nxt if isinstance(nxt, str) and nxt else None,
        posted_at=posted_at_of(head.head),
    )
    if not include_legacy or stop is None:
        return Verdict(SettledClass.NOT_SETTLED, "legacy" if stop is not None else "")
    if stop.status is StopStatus.DONE:
        return Verdict(SettledClass.LEGACY_DONE, "not_done")
    if stop.status is StopStatus.BLOCKED_ON:
        return Verdict(SettledClass.LEGACY_BLOCKED, "not_done")
    return Verdict(SettledClass.UNCLASSIFIED, "not_done")


def classify(
    head: ThreadHead,
    *,
    closer: str,
    now: datetime,
    grace: timedelta,
    roster: Mapping[str, Role],
    owner_kind: OwnerKind,
    include_legacy: bool = False,
) -> Verdict:
    """The class magickit would answer for ``head`` (see the module docstring for the order)."""
    if not head.head_msg_id:
        return Verdict(SettledClass.UNREADABLE, "head_unknown")
    if head.owner == PR_GATE_THREAD_OWNER and PR_GATE_THREAD_TAG in head.tags:
        return Verdict(SettledClass.PR_GATE_LEDGER, "pr_gate_ledger")

    disposition = head.head.get("disposition")
    if not isinstance(disposition, dict):
        return _legacy(head, roster, include_legacy)
    if disposition.get("kind") != "done":
        return Verdict(SettledClass.NOT_SETTLED, "not_done")

    body = head.head.get("content")
    stop = stop_line_of(
        body if isinstance(body, str) else "",
        roster,
        posted_at=posted_at_of(head.head),
    )
    if stop is None or stop.status is not StopStatus.DONE:
        return Verdict(SettledClass.NOT_ELIGIBLE, "body-disagrees")
    if head.head.get("next_participant") is not None:
        return Verdict(SettledClass.NOT_ELIGIBLE, "names_successor")
    if GATE_TAG in head.tags:
        return Verdict(SettledClass.GATE_PENDING, "NaysayerReviewStaleError")
    if head.owner and head.owner == closer:
        return Verdict(SettledClass.OWNER_CAN_CLOSE, "owner_is_author")

    role = head.head.get("role")
    if role != SETTLED_DISPOSITION_ROLE:
        kind = f"{role}-done" if isinstance(role, str) and role else "role-unknown"
        return Verdict(SettledClass.NOT_ELIGIBLE, kind)

    posted = parse_timestamp(head.head.get("timestamp"))
    if posted is None:
        return Verdict(SettledClass.NOT_ELIGIBLE, "timestamp_unreadable")
    if now - posted < grace:
        return Verdict(SettledClass.DEFERRED, "grace_pending", due_at=posted + grace)

    if owner_kind is OwnerKind.DELEGATED:
        if head.human_trace:
            return Verdict(SettledClass.HUMAN_TRACE, "human_trace")
        return Verdict(SettledClass.WOULD_CLOSE)
    if owner_kind is not OwnerKind.AGENT:
        return Verdict(SettledClass.OWNER_PENDING, _OWNER_REASON[owner_kind])
    return Verdict(SettledClass.WOULD_CLOSE)


#: How an enabled close's refusal maps back onto a class. Keyed by magickit's
#: ``details.reason`` first, then by ``error_type``. Anything else is ``refused``, verbatim.
REFUSAL_REASON_CLASS: Mapping[str, SettledClass] = {
    "head_moved": SettledClass.HEAD_MOVED,
    "grace_pending": SettledClass.DEFERRED,
    "owner_human": SettledClass.OWNER_PENDING,
    "owner_unresolved": SettledClass.OWNER_PENDING,
    "owner_missing": SettledClass.OWNER_PENDING,
    "owner_lookup_unavailable": SettledClass.OWNER_PENDING,
    "owner_is_author": SettledClass.OWNER_CAN_CLOSE,
    "gate_disabled_on_gated_thread": SettledClass.GATE_PENDING,
    "not_done": SettledClass.NOT_ELIGIBLE,
    "names_successor": SettledClass.NOT_ELIGIBLE,
    "role_not_eligible": SettledClass.NOT_ELIGIBLE,
    "timestamp_unreadable": SettledClass.NOT_ELIGIBLE,
    "pr_gate_ledger": SettledClass.PR_GATE_LEDGER,
}
REFUSAL_ERROR_TYPE_CLASS: Mapping[str, SettledClass] = {
    # msg-8328 §1: the gate runs first and a proposer's done is newer than any review.
    "NaysayerReviewStaleError": SettledClass.GATE_PENDING,
    "NaysayerReviewRequiredError": SettledClass.GATE_PENDING,
    "NaysayerChangesRequestedError": SettledClass.GATE_PENDING,
}


def refusal_class(error_type: str | None, details_reason: str | None) -> SettledClass:
    if details_reason and details_reason in REFUSAL_REASON_CLASS:
        return REFUSAL_REASON_CLASS[details_reason]
    if error_type and error_type in REFUSAL_ERROR_TYPE_CLASS:
        return REFUSAL_ERROR_TYPE_CLASS[error_type]
    return SettledClass.REFUSED


__all__ = [
    "GATE_TAG",
    "HUMAN_INDEPENDENCE_CLASS",
    "HUMAN_OWNER_ROLES",
    "HUMAN_TRACE_LINE_RE",
    "LISTED_CLASSES",
    "PRODUCT_OWNER_ROLE",
    "REFUSAL_ERROR_TYPE_CLASS",
    "REFUSAL_REASON_CLASS",
    "SETTLED_CLOSE_DELEGATED_OWNERS",
    "SETTLED_DISPOSITION_ROLE",
    "OwnerKind",
    "SettledClass",
    "ThreadHead",
    "Verdict",
    "classify",
    "history_has_human_trace",
    "is_delegated_owner",
    "is_human_name",
    "is_protected_owner",
    "message_has_human_trace",
    "parse_timestamp",
    "refusal_class",
]
