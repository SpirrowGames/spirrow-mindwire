"""Phase 1 value objects — ADR-2026-05-21-06 (Accepted v2.1) §2.

These are the in-memory contract types exchanged between the dispatcher
and adapters. Unlike the Phase 0 ``schema/`` package (pydantic models that
validate / serialize on-disk YAML+JSONL, ADR-06 §6 *discard* target),
these are plain ``@dataclass`` value objects per ADR-06 §2 — no on-disk
representation, no pydantic validation at this layer.

Type ↔ ADR-06 §-boundary mapping is kept 1:1 with :mod:`ports` (§3):
this module is §2 only.

ULID-typed fields are plain ``str`` (annotated ``# ULID`` per the ADR);
timestamp fields are ``datetime`` (``# iso_z`` per the ADR). The ULID /
UTC conventions are inherited from Phase 0 (ADR-06 §6 / I6), but the
*validation* of those strings is a dispatcher/adapter concern, not a
property of the value object.

Invariant cross-references (enforced in T13, see ADR-06 Implementation
Notes): I2 (SessionHandle identity equality) is realised here via
``eq=False`` on :class:`SessionHandle`; the remaining invariants (I4 / I5
/ I7 / I8 / I9) constrain *behaviour* in the dispatcher, not these types.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import StrEnum
from typing import Any, Literal, TypeAlias

# --------------------------------------------------------------------------- #
# §2.6 Enums
# --------------------------------------------------------------------------- #


class Role(StrEnum):
    """A thread role an adapter session can be spawned for (ADR-06 §2.6)."""

    PROPOSER = "proposer"
    NAYSAYER = "naysayer"
    IMPLEMENTER = "implementer"


class Capability(StrEnum):
    """What an adapter can do; gates ``AdapterRegistry.qualified_for`` (§2.6).

    ``NAYSAYER_QUALIFIED`` carries the architecture-level naysayer
    independence enforcement inherited from ADR-05 (a session running the
    same model as ``main`` must not be assigned the naysayer slot).
    """

    READ_THREAD = "read_thread"
    POST_REPLY = "post_reply"
    EXECUTE_CODE = "execute_code"
    NAYSAYER_QUALIFIED = "naysayer_qualified"


class SessionState(StrEnum):
    """Adapter session lifecycle state (ADR-06 §2.6).

    The allowed transitions between these states are I8 (ADR-06 §4),
    enforced by the dispatcher FSM in T13 — not by this enum.
    """

    IDLE = "idle"  # spawned, awaiting events
    PROCESSING = "processing"
    HALTING = "halting"
    HALTED = "halted"
    FAILED = "failed"


class EventType(StrEnum):
    """Discriminator for :class:`ChatroomEvent` (ADR-06 §2.3)."""

    NEW_MESSAGE = "new_message"
    THREAD_CLOSED = "thread_closed"
    ROLE_REASSIGNED = "role_reassigned"  # Phase 2+
    PEER_HALTED = "peer_halted"


# --------------------------------------------------------------------------- #
# §2.1 ThreadRef
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ThreadRef:
    """Uniquely identifies a thread in the ChatRoom (ADR-06 §2.1).

    Replaces the discarded Phase 0 ``schema.ThreadMeta`` (filesystem-shaped
    superset with ``awaiting_from`` / ``retry_count`` etc.).
    """

    project_id: str
    thread_id: str  # ULID
    chatroom_uri: str  # resource URI on the magickit chatroom


# --------------------------------------------------------------------------- #
# §2.2 SessionHandle
# --------------------------------------------------------------------------- #


@dataclass(frozen=True, eq=False)
class SessionHandle:
    """Opaque token the dispatcher uses to refer to an adapter session (§2.2).

    Adapter-specific resources (pid / browser tab id / HTTP session token)
    are never leaked through this token; they surface only via
    :attr:`HealthStatus.details` for observability (I2).

    ``session_id`` vs ``instance_id`` (ADR-2026-05-24-08 §2.1): ``session_id``
    is a per-spawn ULID that changes on every (re-)spawn, whereas
    ``instance_id`` is the *stable* per-instance label (e.g.
    ``"implementer-1"``) that identifies the same individual across re-spawns
    and is the SOT for the chatroom reply author (I3 v2.2, ADR-06 amendment).
    Phase 1 is 1-role-1-instance so ``instance_id`` is ``mint_instance_id``'s
    ``"{role}-1"``; the ``-2`` … suffix seam is Phase 2.

    ``eq=False`` is **load-bearing** (ADR-06 §4 I2): equality must be
    *identity* equality (Python ``is``), never value equality. With
    ``eq=False`` the dataclass leaves ``__eq__`` / ``__hash__`` as
    ``object``'s identity-based implementations, so two ``spawn()`` results
    whose fields happen to coincide are still distinct sessions and remain
    usable as ``dict`` keys by identity. Adding ``instance_id`` does **not**
    change this: two handles sharing an ``instance_id`` are still distinct
    objects (a re-spawn is a new session of the same instance). ``frozen=True``
    keeps the token immutable. Do **not** add ``eq=True`` or override
    ``__eq__`` / ``__hash__``.
    """

    session_id: str  # ULID, per-spawn
    instance_id: str  # stable per-instance label, e.g. "implementer-1" (ADR-08 §2.1)
    adapter_id: str
    thread_ref: ThreadRef
    role: Role
    started_at: datetime  # iso_z


def mint_instance_id(role: Role) -> str:
    """Mint the Phase 1 ``instance_id`` for ``role`` → ``"{role}-1"``.

    Phase 1 (ADR-2026-05-24-08 §1 近期スコープ) runs 1 role = 1 instance, so a
    role's instance is always its ``-1``. This function is the **seam** for
    Phase 2 parallel instances: when the dispatcher spawns the Nth concurrent
    instance of a role it will allocate an incrementing ``-2`` / ``-3`` …
    suffix here. Kept beside :class:`Role` (a pure label policy) rather than in
    the dispatcher so both the dispatcher and the watcher's :class:`WatchSpec`
    default share one source (ADR-08 §5 names ``dispatcher/core.py``; placed
    here to avoid a value-object → dispatcher import — see T24 report).
    """
    return f"{role.value}-1"


# --------------------------------------------------------------------------- #
# §2.3 ChatroomEvent
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class NewMessagePayload:
    """Payload for :attr:`EventType.NEW_MESSAGE` events (ADR-06 §2.3)."""

    msg_id: str  # chatroom-side message ID
    author: str  # "human" / role string
    body: str
    parent_msg_id: str | None


EventPayload: TypeAlias = NewMessagePayload
"""Payload union discriminated by :attr:`ChatroomEvent.event_type` (§2.3).

ADR-06 §2.3 defines only :class:`NewMessagePayload` (the only Phase 1
event carrying a structured payload). ``THREAD_CLOSED`` / ``PEER_HALTED``
carry no structured payload and ``ROLE_REASSIGNED`` is Phase 2+. Additional
payload dataclasses join this union as their ``EventType``s are
implemented.

NOTE (PR-A, for main ADR-verify): the union currently being a single
member is a faithful reading of the ADR (which only specifies
``NewMessagePayload``); flag if a richer Phase 1 payload set is intended.
"""


@dataclass(frozen=True)
class ThreadContextMessage:
    """One prior thread message, carried to a dispatched turn as ground truth."""

    msg_id: str
    author: str
    body: str


@dataclass(frozen=True)
class ThreadContext:
    """What the thread looked like when a turn was dispatched (T-dispatched-turn D-3).

    A dispatched role used to receive the triggering message and nothing else, so
    it could not see the design it was implementing or the decision it was
    disputing. This carries a **bounded** view of the rest.

    Bounded, not complete: threads reach 188 messages / 807k characters (measured
    across both live projects, 2026-08-16), so the whole thread cannot travel. The
    selection policy lives in :mod:`spirrow_mindwire.thread_context`; this type
    only records what was selected — and, critically, :attr:`omitted_count`, so the
    renderer can say out loud that the view is partial. A partial thread presented
    as a complete one is worse than one message, because it reads as sufficient.

    ``opener`` is the thread's ``propose`` message. It is kept unconditionally (it
    defines the subject) and is exempt from the recent-window budget, so it is
    ``None`` only when the thread has no message other than the trigger.
    """

    opener: ThreadContextMessage | None
    recent: tuple[ThreadContextMessage, ...]
    omitted_count: int
    total_count: int


@dataclass(frozen=True)
class ChatroomEvent:
    """An event the dispatcher delivers to an adapter (ADR-06 §2.3).

    ``event_id`` is the ULID dedup key (I4); ``occurred_at`` is the ULID-
    derived monotonic timestamp ordering used for per-session FIFO (I9).

    ``thread_context`` (T-dispatched-turn-gets-one-message D-3) is the bounded
    view of the rest of the thread. It rides on the **event**, not on the spawn,
    and that placement is load-bearing: the conductor spawns one session per
    identity and reuses it for every round, while the thread grows each round, so
    a spawn-time snapshot would be round one's thread forever. ``None`` means no
    context was supplied (the watcher path) and the prompt renders exactly as it
    did before this field existed.

    ``retry_notice`` (T-retry-once-before-quarantine D-4) is a fixed paragraph telling the turn
    that the previous launch on this same message failed. Like ``thread_context`` it rides on the
    event, and it is rendered as its own prompt block, so the trigger message's body stays the
    author's text. ``None`` is the default and leaves the prompt byte-for-byte as before. Whether
    it is set is decided by the conductor (:mod:`spirrow_mindwire.conductor.retry_notice`), never
    by an adapter.
    """

    event_id: str  # ULID, dedup key
    event_type: EventType
    thread_ref: ThreadRef
    occurred_at: datetime  # iso_z
    payload: EventPayload  # union by event_type
    thread_context: ThreadContext | None = None
    retry_notice: str | None = None
    # T-naysayer-exhaustive-first-then-scoped D2. Set only by the conductor, only on a naysayer
    # dispatch: the round it counted (1 + that persona's earlier posts in this thread), and from
    # round 2 the REVIEW ROUND line. Both ``None`` off the conductor path; the prompt is unchanged.
    review_round: int | None = None
    review_round_notice: str | None = None
    # T-naysayer-conditional-proceed-on-small-fixmin (PR 2). Set only by the conductor, only on a
    # naysayer dispatch, and only when the project's ``conditional_proceed`` is ``issuing``: the
    # notice offering the conditional exit. ``None`` everywhere else; the prompt is unchanged.
    conditional_proceed_notice: str | None = None
    # T-naysayer-invents-next-participant D-1. Set only by the conductor, on every dispatch, for
    # every role: the participants a NEXT: line may name (``handoff.build_roster_notice``).
    # ``None`` off the conductor path or for an empty roster; the prompt is unchanged.
    roster_notice: str | None = None
    # T-thread-relations-unused-so-parallel-rule-cannot-be-checked D-2 (msg-9729): the observed
    # cross-thread references and merges of this thread, from the per-tick index. Set only by the
    # conductor, every role, every dispatch. Facts only: nothing routes on it and it never stops a
    # dispatch. ``None`` (no index, or no reference) leaves the prompt unchanged.
    references_notice: str | None = None
    # T-discretion-precedents-inject-into-role-turns D-2: the human-approved discretion precedents
    # read for THIS turn (:class:`spirrow_mindwire.precedents.PrecedentsInjector`). Set only by the
    # conductor, for every role, every dispatch. ``None`` (no source, empty, or a failed fetch or
    # check) leaves the prompt unchanged.
    precedents_notice: str | None = None
    # The same turn's ``<!-- precedents: … -->`` line; the dispatcher stamps it on the turn's post
    # through ``append_markers``, BEFORE the source/attest lines so the attest stamp stays last
    # (PR-1b). ``None`` (precedents not wired) stamps nothing.
    precedents_marker: str | None = None
    # The thread's tags, as the reader saw them (``chatroom_get_thread`` ``thread.tags``).
    # ``None`` = not read. The naysayer's tier routing reads the ``n3-sensitive`` marker
    # here and treats ``None`` as "marked" (ADR-14 §7.3, fail-safe to the Gemini tier).
    thread_tags: tuple[str, ...] | None = None
    # ADR-2026-10-09-23 unit 1 (design v1.2 B-3 step 6): the thread branch the git-sync hook put
    # the clone on, set by the dispatcher after ``pre_turn``. Information for the role session,
    # not a rule it must follow (D7). ``None`` (sync off) leaves the prompt byte-for-byte as before.
    git_branch: str | None = None
    # T-human-call-priority-interrupt (v1.4): "this thread yielded to a Summon and main moved
    # meanwhile". Same placement rules as ``retry_notice``; set only by the conductor
    # (:mod:`spirrow_mindwire.conductor.summon`). ``None`` leaves the prompt unchanged.
    resume_notice: str | None = None
    # T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-1b (v1.7): where the last retreat of
    # this thread's dirty clone put the WIP (:mod:`spirrow_mindwire.clone_retreat_log`). Set only by
    # the conductor, only on the first implementer dispatch of a run that finds an undelivered
    # record. Same placement rules as ``retry_notice``; ``None`` leaves the prompt unchanged.
    clone_retreat_notice: str | None = None


# --------------------------------------------------------------------------- #
# §2.4 ReplyDraft
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ReplyDraft:
    """An adapter's reply, before the dispatcher completes it (ADR-06 §2.4).

    The adapter does **not** know about the ChatRoom, so post-API params
    are absent. The dispatcher fills ``author = session.role`` /
    ``thread_ref`` / ``posted_at`` / ``session_id`` / ``adapter_id`` and
    assigns the I5 ``reply_seq`` when the draft arrives (adapter never sets
    these).
    """

    body: str  # markdown
    reply_to_msg_id: str | None
    adapter_metadata: dict[str, Any]  # adapter-specific trace (model_id, tokens, ...)


# --------------------------------------------------------------------------- #
# Preflight attestation (P-1b — msg-953 §2, Tier-C msg-954 §3)
# --------------------------------------------------------------------------- #

AttestationScope: TypeAlias = Literal["turn", "probe"]
"""What an :class:`AttestationRecord`'s rows are rows of — see its ``scope`` field."""


# How a SET of backend names is written into one ``AttestationRecord.backend`` / ``.expected``
# value (ADR-14 §7.6: the codex tier accepts ``codex|gemini-fallback``). Sorted, so one set has
# one spelling; ``|`` collides with neither the marker's field separator nor ``=``. Lives here,
# beside the record, so the preflight can write it without importing the marker builder
# (msg-834 §2 (c)).
_BACKEND_SET_SEP = "|"


def join_backends(backends: frozenset[str]) -> str:
    """Render a backend set as one record field value (sorted, ``|``-joined)."""
    return _BACKEND_SET_SEP.join(sorted(backends))


def split_backends(value: str) -> frozenset[str]:
    """Inverse of :func:`join_backends`. Empty members are dropped."""
    return frozenset(part.strip() for part in value.split(_BACKEND_SET_SEP) if part.strip())


@dataclass(frozen=True)
class AttestationRecord:
    """A server-side **observation** of where a session's inference resolved.

    Epistemically distinct from the source marker, and that distinction is the
    entire reason it renders on its own line (Tier-C msg-954 §3: "``attest:``
    を別行に分離 (観測結果は ``source:`` と認識論的地位が違う)"):

    - ``source:`` re-states **how the session was configured**. Every field is
      a tautology over the options object (:mod:`spirrow_mindwire.source_marker`
      D1). It can be rendered without asking anything of anyone.
    - ``attest:`` reports **what a server-side accounting record said** after a
      preflight request was actually made. It is an observation, it can fail,
      and it is absent whenever no preflight ran.

    **Never populated from model output.** msg-953 §1.3 measured the reason
    with server-side ground truth: the same Gemini backend answered "I am part
    of the Claude model family" under one system prompt and "I am a member of
    the Gemini model family" under another, while the cost row recorded
    ``backend: gemini`` in both cases. Self-report is not unstable, it is
    *steerable* — and we are the ones steering it, via our own
    ``system_prompt``. The accounting row is the only thing in the loop the
    model cannot write. **The row wins.**

    ``backend`` and ``expected`` are separate fields on purpose. P-2 fails
    closed on a mismatch, so a mismatching record should not normally reach a
    post; rendering both regardless means the line can never be read as
    "verified" from its shape alone — a reader compares the two values.

    Fields
    ------
    tier
        The model alias requested (``options.model``), e.g. ``naysayer``.
    backend
        The backend name the server's own accounting row attributed the
        request to, e.g. ``gemini``. **Read back from the server, never from
        the response body.**
    expected
        The backend the configuration says ``tier`` should resolve to. The
        single SOT for this value lives with the naysayer principles (P-2).
    route
        The authority (``host:port``) the preflight was sent to — same
        normalisation as the ``source:`` line's ``route`` field.
    probe
        An identifier for the accounting row(s) that were read back (e.g.
        ``cost-row#5992``), so a human can re-open the same evidence.
    scope
        **What those rows are rows of** (T-per-turn-backend-attestation).
        ``"turn"``: the rows the naysayer turn itself caused, joined to it by a
        per-turn trace id — the record speaks for the verdict it is stamped on.
        ``"probe"``: the rows of a separate two-token preflight request made
        before the turn — the record speaks for the route at that instant, not
        for the tokens of the turn. Every post stamped before this field existed
        is ``"probe"`` in fact, and the parser reads the six-field form that way.
    at
        When the observation was made. Timezone-aware; rendered in UTC.
    """

    tier: str
    backend: str
    expected: str
    route: str
    probe: str
    scope: AttestationScope
    at: datetime


# --------------------------------------------------------------------------- #
# §2.5 HealthStatus / ErrorInfo
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class ErrorInfo:
    """Structured error attached to :class:`HealthStatus` (ADR-06 §2.5).

    ``code`` is the single SOT for an adapter failure's catalog code
    (``adapter.*`` / §3.4 Port exception cross-reference, Option (i) per
    ADR-06 §3.4): exception codes live here, **not** duplicated in
    :attr:`HealthStatus.details` (§3-axis dual-management avoidance).
    """

    code: str  # "adapter.timeout" / "adapter.auth_failed" / ... (catalogued)
    message: str
    raised_at: datetime


@dataclass(frozen=True)
class HealthStatus:
    """Adapter session health snapshot (ADR-06 §2.5).

    ``details`` is an observability-only escape hatch (I2): it may carry
    adapter-specific runtime values (pid / tab_id / http_session_status)
    for logging / dashboards, but the dispatcher must **not** use
    ``details`` values in decision branches, and exception codes are not
    duplicated here (they live in :attr:`ErrorInfo.code`).
    """

    state: SessionState
    last_active_at: datetime
    error: ErrorInfo | None
    details: dict[str, Any]  # adapter-specific, observability only (I2)
    # Exit evidence (T-duplicate-dispatch-onto-one-thread-has-no-detector, design v8): ``True`` only
    # when the adapter read its session's process count as 0 after halting it — the CLI and every
    # descendant. ``False`` = halted but no such evidence; ``None`` = not halted yet, or an adapter
    # that cannot produce the evidence. A typed field, not ``details``: a caller may branch on it.
    exit_confirmed: bool | None = None


# --------------------------------------------------------------------------- #
# Event log entry (§3.1 SpawnContext.on_event_log parameter)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Event:
    """One entry in the flat JSONL Event log (ADR-06 §6 / I6 inherited
    convention: ``event_id`` ULID required, no message body, N+1 allowed).

    Emitted via :attr:`ports.SpawnContext.on_event_log` as an
    *observational* channel only (I7: no control-flow semantics; a raising
    callback is isolated by the dispatcher and never breaks the main flow).

    NOTE (PR-A, for main ADR-verify): ADR-06 §2 does not give ``Event``'s
    field list explicitly — it appears only in the §3.1 ``on_event_log``
    signature. This is a minimal Phase 1 shape honouring the §6 JSONL
    conventions. The concrete ``fields`` key set (e.g. ``author`` /
    ``model_id`` unified per Implementation Notes naming-hygiene anchor #6)
    is firmed up + enforced in T13. Flag if a different ``Event`` shape is
    intended.
    """

    event_id: str  # ULID
    occurred_at: datetime  # iso_z
    kind: str  # event-log entry type/name (no message body — I6)
    fields: dict[str, Any] = field(default_factory=dict)


__all__ = [
    "AttestationRecord",
    "AttestationScope",
    "Capability",
    "ChatroomEvent",
    "ErrorInfo",
    "Event",
    "EventPayload",
    "EventType",
    "HealthStatus",
    "NewMessagePayload",
    "ReplyDraft",
    "Role",
    "SessionHandle",
    "SessionState",
    "ThreadContext",
    "ThreadContextMessage",
    "ThreadRef",
    "join_backends",
    "mint_instance_id",
    "split_backends",
]
