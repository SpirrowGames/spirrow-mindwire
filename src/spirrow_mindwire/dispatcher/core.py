"""Dispatcher core — ADR-2026-05-21-06 §4 (T13 Step 2 live dispatch loop).

Wires the registry, adapters, and ChatroomGateway into the live path:
spawn a role's session, route ChatroomEvents to it (dedup I4, per-session
FIFO I9), and complete + post the adapter's replies (I5 idempotency_key).
The dispatcher provides each session's :class:`SpawnContext` callbacks —
``on_reply`` (reply completion → gateway) and ``on_event_log``
(observational, I7-isolated).

Out of scope here (Step 3 / Phase 1 dogfood): retry / dead-letter on
gateway failure (a failed post propagates and fails the delivery,
fail-loud), §8 smoke test, ChatroomWatcher (T14) intake.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace

from ..clone_guard import CloneGuard, DirtyCloneError, DirtyCloneReason
from ..exceptions import SpawnRefusedBeforeStart
from ..executor_pool.local_gate import LocalExecutorGate
from ..git_sync import GitSyncHook, GitSyncParkError, ThreadBranch
from ..pin_ignore import ensure_pin_ignored
from ..ports import AdapterRegistry, RoleAdapter, SpawnContext
from ..source_marker import append_markers
from ..spec_pin import SpecPinWriter
from ..turn_ref_snapshot import (
    RefSnapshotUnrecordedError,
    SnapshotStoreError,
    TurnRefSnapshotStore,
)
from ..value_objects import (
    ChatroomEvent,
    Event,
    HealthStatus,
    ReplyDraft,
    Role,
    SessionHandle,
    ThreadRef,
)
from .dedup import DEFAULT_DEDUP_SET_SIZE, EventDedup
from .event_log import delivery_failed_event, reply_sent_event
from .gateway import ChatroomGateway
from .session_fsm import SessionStateMachine

logger = logging.getLogger(__name__)

EventSink = Callable[[Event], Awaitable[None]]
"""Async sink for observational Event-log entries (flat JSONL writer at runtime)."""


class NoQualifiedAdapterError(LookupError, SpawnRefusedBeforeStart):
    """Raised by :meth:`Dispatcher.spawn_instance` when no adapter qualifies for a role.

    Raised before any adapter is called, so it carries the
    :class:`~spirrow_mindwire.exceptions.SpawnRefusedBeforeStart` marker (Bohr msg-10333 v2.1).
    """


class BlankInstanceIdError(ValueError, SpawnRefusedBeforeStart):
    """Raised by :meth:`Dispatcher.spawn_instance` for an empty/blank ``instance_id``.

    A :class:`ValueError` as before (existing ``except ValueError`` still catches it), and marked
    :class:`~spirrow_mindwire.exceptions.SpawnRefusedBeforeStart`: it is raised before any
    adapter is called (Bohr msg-10333 v2.1).
    """


class UnknownSessionError(KeyError):
    """Raised for a SessionHandle the dispatcher did not spawn."""

    def __init__(self, session_id: str) -> None:
        super().__init__(session_id)
        self.session_id = session_id

    def __str__(self) -> str:
        return f"dispatcher has no session {self.session_id!r}"


@dataclass
class _DispatchSession:
    adapter: RoleAdapter
    fsm: SessionStateMachine
    lock: asyncio.Lock
    handle: SessionHandle | None = None
    reply_seq: int = 0
    # T-discretion-precedents-inject-into-role-turns D-3: the ``<!-- precedents: … -->`` line of
    # the event being delivered. Set under ``lock`` right before ``deliver_event``, read by
    # ``_handle_reply`` (which runs inside that same delivery), so a reply carries its own turn's.
    precedents_marker: str | None = None


class Dispatcher:
    """Routes ChatroomEvents to adapter sessions and posts their replies."""

    def __init__(
        self,
        *,
        registry: AdapterRegistry,
        gateway: ChatroomGateway,
        event_sink: EventSink | None = None,
        dedup_size: int = DEFAULT_DEDUP_SET_SIZE,
        spec_pin_writer: SpecPinWriter | None = None,
        clone_guard: CloneGuard | None = None,
        git_sync: GitSyncHook | None = None,
        ref_snapshot_store: TurnRefSnapshotStore | None = None,
        executor_gate: LocalExecutorGate | None = None,
    ) -> None:
        if executor_gate is not None and clone_guard is None:
            # The local observation IS the clone guard's same-tick result (§7 (d)); without the
            # guard there is nothing that says the local executor is free.
            raise ValueError(
                "executor_gate needs a clone_guard: the local observation is its result"
            )
        self._registry = registry
        self._gateway = gateway
        self._event_sink = event_sink
        self._dedup = EventDedup(max_size=dedup_size)
        self._sessions: dict[SessionHandle, _DispatchSession] = {}
        # SPEC-2026-09-20-pin-hardening-and-id-audit §2.1 D-32: the dispatcher
        # writes `.mindwire/pin` before EVERY implementer / naysayer dispatch.
        # The writer knows the target repo root and the (currently-empty) thread
        # → SPEC-id mapping; a ``None`` here means the caller opted out (tests
        # and the pre-SPEC-2026-09-20 code path that does not need pin writing).
        # Production paths (`loop_runner.build_loop` /
        # `loop_runner.build_conductor`) always inject a writer. See the note on
        # concurrency in ``spec_pin.SpecPinWriter``.
        self._spec_pin_writer = spec_pin_writer
        # T-timed-out-implementer-turn-leaves-dirty-shared-clone (design v4 D-1): checked before
        # EVERY dispatch, all roles, ahead of the pin write (and preceded by ensure_pin_ignored on
        # the same repo_dir — T-clone-guard-pin-ignored-only-in-mindwire D-1). ``None`` = caller
        # opted out (tests); the composition root injects one whenever it knows
        # ``[loop].repo_dir``.
        self._clone_guard = clone_guard
        # ADR-2026-10-09-23 unit 1 (design v1.2): ``None`` unless ``[turn.git] sync = true`` — then
        # no git runs here beyond the clone guard's (INV-0). Pre-turn runs after the guard, so a
        # clone an earlier turn left dirty is exit 8, never this thread's park (B-3).
        self._git_sync = git_sync
        # T-check-pushed-misreads-narrow-fetch-refspec-and-stale-branches D-2' 1: before every
        # implementer dispatch the clone's ``refs/heads`` state is recorded here, and the adapter
        # starts only once that write succeeded. Used only together with ``clone_guard`` (same
        # repo_dir). ``None`` = not wired: nothing is recorded and the CONTINUE check judges
        # every branch, exactly as before.
        self._ref_snapshot_store = ref_snapshot_store
        # ADR-2026-10-09-23 unit 4a-2 (§7 (d)): the executor selector on the local path, asked
        # after the clone guard and before the ref snapshot / git sync / pin write. The
        # composition root injects one whenever it injects a clone guard; without ``[executors]``
        # its ledger is the implicit one, so it always answers Dispatch(local) (INV-0, pinned by
        # tests/test_executor_pool_local_gate.py::
        # test_inv0_dispatch_runs_same_tick_without_magickit).
        self._executor_gate = executor_gate

    @property
    def ref_snapshot_store(self) -> TurnRefSnapshotStore | None:
        """Where implementer launches record their starting ref state (``None`` = not wired)."""
        return self._ref_snapshot_store

    @property
    def clone_guard(self) -> CloneGuard | None:
        """The pre-dispatch clone guard (``None`` when adapters were injected by a test)."""
        return self._clone_guard

    async def spawn_instance(
        self,
        thread_ref: ThreadRef,
        role: Role,
        instance_id: str,
        *,
        cc_session_uuid: str | None = None,
    ) -> SessionHandle:
        """Spawn a qualified adapter session as instance ``instance_id``.

        ``role`` is retained (Instance attribute) for adapter selection;
        ``instance_id`` is the stable per-instance label (ADR-2026-05-24-08
        §2.2) handed to the adapter via :attr:`SpawnContext.own_instance_id`
        so it lands on the returned :class:`SessionHandle`. Phase 1 callers
        mint it with :func:`~spirrow_mindwire.value_objects.mint_instance_id`
        (``"{role}-1"``); the dispatcher does not mint here (parallel
        allocation is a caller/Phase 2 concern, the seam is in ``mint_*``).

        Phase 1 policy = first qualified adapter (registry lookup only;
        ADR-06 §3.2 ``qualified_for`` policy-isation is Phase 2). Raises
        :class:`NoQualifiedAdapterError` if none qualify (e.g. no
        ``NAYSAYER_QUALIFIED`` adapter for the naysayer slot — ADR-05 §5).
        Raises :class:`ValueError` (:class:`BlankInstanceIdError`) on an empty/blank
        ``instance_id``: it becomes
        the chatroom reply author (I3 v2.2), so a blank label would post an
        author-less reply. Phase 1's only caller (``WatchSpec``) always mints a
        non-empty id, but this Port is the Phase 2 public surface — fail loud.

        ``cc_session_uuid`` is the Claude Code session uuid the caller already declared on the
        session board (design v6, T-duplicate-dispatch-onto-one-thread-has-no-detector); it is
        handed to the adapter through :attr:`SpawnContext.cc_session_uuid`. ``None`` = as before.
        """
        if not instance_id.strip():
            raise BlankInstanceIdError("spawn_instance requires a non-empty instance_id")
        candidates = self._registry.qualified_for(role)
        if not candidates:
            raise NoQualifiedAdapterError(f"no adapter qualified for role {role.value!r}")
        adapter = candidates[0]
        session = _DispatchSession(adapter=adapter, fsm=SessionStateMachine(), lock=asyncio.Lock())

        async def on_reply(draft: ReplyDraft) -> None:
            await self._handle_reply(session, draft)

        ctx = SpawnContext(
            on_reply=on_reply,
            on_event_log=self._on_event_log,
            own_role=role,
            own_instance_id=instance_id,
            cc_session_uuid=cc_session_uuid,
        )
        handle = await adapter.spawn(thread_ref, role, ctx)
        session.handle = handle
        self._sessions[handle] = session
        return handle

    async def dispatch(self, handle: SessionHandle, event: ChatroomEvent) -> None:
        """Route one event to its session (I4 dedup + I9 per-session FIFO)."""
        session = self._sessions.get(handle)
        if session is None:
            raise UnknownSessionError(handle.session_id)
        if self._dedup.seen(event.event_id):
            return  # I4: this ULID event_id was already processed
        # Mark before delivery — required for correct dedup under concurrency
        # (marking after the await would let two concurrent same-event_id
        # dispatches both pass seen()). A failed delivery is therefore not
        # retried under the same event_id: Phase 1 is fail-loud; retry /
        # dead-letter (and any dedup redesign it needs) is out of scope.
        self._dedup.mark(event.event_id)
        # SPEC-2026-09-20-pin-hardening-and-id-audit §2.1 D-32: write
        # `.mindwire/pin` BEFORE delivering to the adapter. The writer is a
        # no-op for roles outside implementer/naysayer (proposer), so
        # ``write_before_dispatch_async`` is safe to call unconditionally. A
        # :class:`~spirrow_mindwire.spec_pin.PinDispatchAbortError` propagates: this
        # is a fail-loud operational fault (mapping refers to a spec file the
        # writer cannot construct a resolved pin from — Bohr msg-3991
        # objection 3). The mapping is keyed by (project, thread); an
        # unmapped thread gets a bootstrap pin.
        #
        # ``write_before_dispatch_async`` defers the blocking file I/O
        # (mkstemp + write + os.replace) to the default thread-pool
        # executor via ``asyncio.to_thread``, so the pin write does not
        # stall other tasks on the event loop (PR-review #335 round-4
        # ADVISORY, human decision: refactor before merge). The await
        # returns only after the write has completed, preserving the
        # "直前に" invariant — the pin is on disk before ``deliver_event``
        # runs.
        # Dirty-clone guard (design v4 D-1) — BEFORE the pin write, so a refused dispatch leaves
        # the clone byte-for-byte as it found it. Every role runs in the same ``repo_dir``, so every
        # role is checked. A :class:`~spirrow_mindwire.clone_guard.DirtyCloneError` propagates
        # unchanged: ``loop_runner.main`` routes it by type to the dirty-clone exit code, and the
        # sweep wrapper does not quarantine on it. The git calls (and the up-to-5 s index.lock
        # wait) block, so they run on the default executor like the pin write below.
        #
        # T-clone-guard-pin-ignored-only-in-mindwire (design v2.1 D-1): ahead of the guard, keep
        # ``/.mindwire/`` in the clone's ``info/exclude`` so the pin the previous dispatch wrote is
        # ignored in every repo, not only in the one whose ``.gitignore`` lists it. Order is
        # ensure → guard → pin write; a failure raises the same ``DirtyCloneError``
        # (``pin_not_ignored``), so it exits 8 like any other refusal.
        if self._clone_guard is not None:
            await asyncio.to_thread(ensure_pin_ignored, self._clone_guard.repo_dir)
            await asyncio.to_thread(self._clone_guard.check)
            if self._executor_gate is not None:
                # Raises ExecutorNotSelectedError (clone untouched) when this turn does not run
                # here; the guard already refused a dirty clone, so the observation is clean.
                await asyncio.to_thread(
                    self._executor_gate.select,
                    thread_id=handle.thread_ref.thread_id,
                    project=handle.thread_ref.project_id,
                    role=handle.role.value,
                    body=getattr(event.payload, "body", "") or "",
                )
            if self._ref_snapshot_store is not None and handle.role is Role.IMPLEMENTER:
                await asyncio.to_thread(
                    self._record_ref_snapshot, self._clone_guard, self._ref_snapshot_store, event
                )
        # Git sync, pre-turn (ADR-2026-10-09-23 unit 1, B-3): after the guard, before the pin
        # write. A park / defer raises out of here with the clone back on the default branch
        # whenever it is clean; the role never sees the event.
        thread_branch: ThreadBranch | None = None
        if self._git_sync is not None:
            thread_branch = await self._git_sync.pre_turn(handle.thread_ref.thread_id)
            event = replace(event, git_branch=thread_branch.name)
        delivered = False
        # Everything after ``pre_turn`` put the clone on the thread branch sits inside this
        # ``try``, so the ``finally`` below runs ``post_turn`` (B-4: "whether the turn returned,
        # raised or was cancelled") even when the pin write raises or is cancelled (PR #473
        # review, REQUEST_CHANGES objection 1). ``post_turn`` itself runs its git to completion
        # under cancellation, and ``pre_turn`` undoes its own checkout when cancelled before it
        # returns (:func:`~spirrow_mindwire.git_sync.hook.run_to_completion`). What ``post_turn``
        # then does is B-4's: switch back when clean, leave a dirty tree as found (next dispatch's
        # clone guard refuses it, exit 8).
        try:
            if self._spec_pin_writer is not None:
                await self._spec_pin_writer.write_before_dispatch_async(
                    handle.role,
                    handle.thread_ref.thread_id,
                    project=handle.thread_ref.project_id,
                )
            # I9: serialize deliver_event per SessionHandle (FIFO by call order; the
            # caller delivers in occurred_at order — ChatRoom msg-id monotonic).
            async with session.lock:
                session.precedents_marker = event.precedents_marker
                try:
                    await session.adapter.deliver_event(handle, event)
                except asyncio.CancelledError:
                    raise  # let cancellation propagate immediately (no FAILED noise)
                except Exception as exc:
                    # §8: record a FAILED event before re-raising (fail-loud).
                    # _on_event_log isolates sink errors (I7).
                    await self._on_event_log(delivery_failed_event(handle, event, exc))
                    raise
            delivered = True
        finally:
            if self._git_sync is not None and thread_branch is not None:
                await self._post_turn(handle, thread_branch, delivered=delivered)

    @staticmethod
    def _record_ref_snapshot(
        guard: CloneGuard, store: TurnRefSnapshotStore, event: ChatroomEvent
    ) -> None:
        """D-2' 1: save the launch's ref state, or refuse the dispatch before the adapter.

        Runs after the clone guard and before git sync / the pin write, so a refusal leaves the
        clone as found. Keyed on the trigger message; an existing snapshot for the key is kept.

        A state-file fault (:class:`RefSnapshotUnrecordedError`: the file could not be read,
        recovered or written) propagates unchanged, so ``loop_runner.main`` exits
        ``REF_SNAPSHOT_UNRECORDED_EXIT_CODE`` and the sweep skips only this candidate
        (T-ref-snapshot-unreadable-file-blocks-thread-forever, design v2 D-2). A failing
        ``ref_snapshot()`` git call is the clone's fault and stays exit 8 (``git_unavailable``).
        """
        msg_id = getattr(event.payload, "msg_id", None)
        try:
            if not isinstance(msg_id, str) or not msg_id:
                raise SnapshotStoreError("event carries no trigger message id")
            refs = guard.ref_snapshot()
            store.record(
                project=event.thread_ref.project_id,
                thread_id=event.thread_ref.thread_id,
                trigger_msg_id=msg_id,
                repo_dir=guard.repo_dir,
                refs=refs,
            )
        except RefSnapshotUnrecordedError:
            raise
        except (SnapshotStoreError, DirtyCloneError) as exc:
            raise DirtyCloneError(
                repo_dir=guard.repo_dir,
                reason=DirtyCloneReason.GIT_UNAVAILABLE,
                head=None,
                detail=f"ref snapshot not recorded: {exc}",
            ) from exc

    async def _post_turn(
        self, handle: SessionHandle, branch: ThreadBranch, *, delivered: bool
    ) -> None:
        """Git sync, post-turn (B-4): runs whether the turn returned, raised or was cancelled.

        After a turn that returned, a :class:`~spirrow_mindwire.git_sync.GitSyncParkError`
        propagates: the conductor turns it into the park notice. After a turn that raised, the
        turn's own exception keeps its routing (``loop_runner.main`` dispatches on its type — exit
        2, the wall-clock budget, quarantine), so the park finding is logged at ERROR and the
        exception in flight continues; the clone is left as found and the next dispatch's clone
        guard refuses it loudly (exit 8) if it is dirty.
        """
        assert self._git_sync is not None
        if delivered:
            await self._git_sync.post_turn(handle.thread_ref.thread_id, branch)
            return
        try:
            await self._git_sync.post_turn(handle.thread_ref.thread_id, branch)
        except GitSyncParkError as park:
            logger.error("git sync post-turn after a failed turn: %s", park.reason_line)
        except Exception:
            logger.exception("git sync post-turn after a failed turn raised; continuing")

    def confirms_exit(self, role: Role) -> bool:
        """Whether the adapter :meth:`spawn_instance` would pick for ``role`` reports exit evidence.

        True only for an adapter that declares ``confirms_exit = True`` (today
        :class:`~spirrow_mindwire.adapters.implementer.ImplementerSdkAdapter`, whose ``halt``
        reads the Job's process count). Design v8 §2-1: only such sessions take part in the
        session board; every other adapter declares nothing.
        """
        candidates = self._registry.qualified_for(role)
        return bool(candidates) and getattr(candidates[0], "confirms_exit", False) is True

    async def health(self, handle: SessionHandle) -> HealthStatus:
        """The adapter's health report for a spawned session."""
        session = self._sessions.get(handle)
        if session is None:
            raise UnknownSessionError(handle.session_id)
        return await session.adapter.health(handle)

    async def halt(self, handle: SessionHandle) -> None:
        """Halt a spawned session via its adapter (idempotent per I8)."""
        session = self._sessions.get(handle)
        if session is None:
            raise UnknownSessionError(handle.session_id)
        await session.adapter.halt(handle)

    async def aclose(self) -> None:
        """Halt every spawned session (best-effort), symmetric with ``ChatroomWatcher.stop()``.

        The watcher records its handles and halts them in ``stop()``; the conductor instead spawns
        sessions directly through this dispatcher (no watcher records the handles), so the conductor
        daemon teardown calls this to halt the adapter sessions — e.g. the Claude SDK subprocess —
        so they disconnect cleanly and don't leak transports at interpreter exit. Halt is idempotent
        (I8); a failing halt is logged and the rest still run. Safe to call when no session is open.
        """
        for handle in list(self._sessions):
            try:
                await self.halt(handle)
            except Exception:
                logger.exception("halt failed during dispatcher aclose; continuing")
        self._sessions.clear()

    async def _handle_reply(self, session: _DispatchSession, draft: ReplyDraft) -> None:
        # Runs inside the adapter's deliver_event (under the session lock) per
        # the SpawnContext.on_reply contract, so reply_seq increments are
        # serialized → I5 monotonic per session.
        if session.handle is None:  # pragma: no cover - handle set before any delivery
            raise RuntimeError("reply emitted before the session handle was assigned")
        handle = session.handle
        session.reply_seq += 1
        idempotency_key = f"{handle.session_id}:{session.reply_seq}"  # I5
        # Harness-stamped source marker (msg-805 D3 / msg-834 §2). Derived
        # from the ``ClaudeAgentOptions`` object the adapter actually handed
        # to the SDK, retrieved through the adapter's public
        # ``source_marker_options`` getter. Msg-834 §2 (c): this dispatch
        # module — not any ``adapters/*`` module — imports the marker
        # builder, so the SDK-facing side of the harness stays free of a
        # marker-generating import.
        #
        # DUCK-TYPED (deliberate, not a formal ``RoleAdapter`` extension):
        # not every adapter has ``ClaudeAgentOptions`` to expose — e.g.
        # :class:`~spirrow_mindwire.adapters.naysayer_lexora.NaysayerLexoraAdapter`
        # is a stateless HTTP client with no SDK-options object, and test
        # fakes don't need one. Formalising the method on the ``RoleAdapter``
        # Protocol (ADR-2026-05-21-06 §3.1) would force every adapter to
        # implement a null getter, which is more coupling than the seam
        # deserves. Adapters that do not expose the getter yield ``None``
        # and the body posts unchanged — the marker is opt-in per adapter,
        # by the presence of the getter.
        #
        # P-1b (msg-953 §2 / Tier-C msg-954 §3): a second, duck-typed getter
        # ``attestation_record`` carries the preflight OBSERVATION. It is a
        # separate getter from ``source_marker_options`` for the same reason it
        # renders on a separate line — configuration and observation are
        # different kinds of claim. Since P-2,
        # :class:`~spirrow_mindwire.adapters.naysayer_sdk.NaysayerSdkAdapter`
        # defines it (it has both getters, so a naysayer post carries both
        # lines); the implementer and proposer define neither, and post exactly
        # the shape they always did.
        #
        # The two getters are looked up INDEPENDENTLY and neither gates the
        # other (T-pr-review-142 msg-960): an adapter may have either, both, or
        # neither. ``append_markers`` is total over both being ``None`` — it
        # returns the body byte-identical — so this call is unconditional. An
        # ``if`` here is exactly what silently discarded the attestation of an
        # options-less adapter before.
        options_getter = getattr(session.adapter, "source_marker_options", None)
        options = options_getter(handle) if callable(options_getter) else None
        attestation_getter = getattr(session.adapter, "attestation_record", None)
        attestation = attestation_getter(handle) if callable(attestation_getter) else None
        body = append_markers(draft.body, options, attestation)
        if session.precedents_marker:
            # Its own line under the source/attest block (single newline, one audit block), or
            # after a blank line when no other marker was stamped.
            sep = "\n" if body != draft.body else "\n\n"
            body = (
                f"{body.rstrip()}{sep}{session.precedents_marker}"
                if body
                else session.precedents_marker
            )
        posted_msg_id = await self._gateway.post_reply(
            handle.thread_ref,
            author=handle.instance_id,  # I3 v2.2 (ADR-06 amendment): author = instance_id
            body=body,
            reply_to_msg_id=draft.reply_to_msg_id,
            idempotency_key=idempotency_key,
            # D-1 (T-dispatched-turn-gets-one-message). The dispatcher has always
            # known the role — it is on the handle, set at spawn — and has never
            # passed it, so every autonomous post recorded ``role: null`` and the
            # I-6 invariant was unarmed for exactly the posts a human never wrote.
            # Taking it from the handle rather than the draft is deliberate: the
            # role is the dispatcher's own assignment, not something the adapter
            # (and hence the model behind it) gets to state about itself.
            role=handle.role,
        )
        await self._on_event_log(
            reply_sent_event(
                handle, draft, posted_msg_id=posted_msg_id, idempotency_key=idempotency_key
            )
        )

    async def _on_event_log(self, event: Event) -> None:
        # I7: observational channel — a raising sink must NOT break the main
        # flow; failures are isolated to an internal log.
        if self._event_sink is None:
            return
        try:
            await self._event_sink(event)
        except Exception:
            logger.warning("event-log sink raised; isolated per I7", exc_info=True)


__all__ = [
    "BlankInstanceIdError",
    "Dispatcher",
    "EventSink",
    "NoQualifiedAdapterError",
    "UnknownSessionError",
]
