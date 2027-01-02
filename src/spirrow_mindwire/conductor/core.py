"""Conductor — the NEXT-driven single-thread design-loop driver (msg-520 / Tier-C decide msg-523).

The conductor replaces the design-loop ``ChatroomWatcher`` auto-reply intake (Obj1, msg-522):
instead of every participant auto-replying to every message (which ping-pongs / steals events,
msg-385), the conductor reads ONE task thread, parses the latest message's ``NEXT: <participant>``
handoff, and dispatches **exactly that one participant** for a single serial turn. The dispatched
role's reply (posted by the existing :class:`~spirrow_mindwire.dispatcher.core.Dispatcher` ->
gateway path) carries the next ``NEXT:``; the conductor reads it and repeats. There is therefore
one actor per turn and no concurrent ``_seen`` watcher engine on this path.

Stop conditions (D-4):

- ``NEXT: human`` — a Tier-C decision point: stop and leave the thread for the human.
- ``NEXT: none`` — the thread is settled.
- a missing / unparseable / unknown ``NEXT:`` (Obj3) — stop and flag a human, never silently halt.
- no progress (the dispatched role posted nothing new) — stop and flag a human.
- the round cap — a runaway backstop.

Naysayer enforcement (Obj2, msg-522/523): the design-time naysayer is *advisory, not a veto*
(ADR-17 D-5), but it must be **consulted at least once** before a design reaches the human. So
when a non-naysayer, non-human participant terminates a turn at ``human`` and no naysayer has
posted in the current segment (since the last ``NEXT: human`` boundary), the conductor forces a
single naysayer turn first, then lets the flow proceed. This enforces *consultation*, not approval
— the human decides. The Q-A reversal (msg-542 Demand 2) extends this: a content-bearing turn that
fails to route (``ABSENT``) is also a human-terminal turn, so it too gets the forced consult before
the human sees the un-reviewed design. The forced consult targets *un-reviewed agent* proposals: it
is skipped when the latest turn is the naysayer's own or the **human's own**, so Obj2 never polices
the human's instructions (an explicit ``NEXT: human`` or an "approved, go" with no ``NEXT:`` line).

Design→implement Tier-C gate (guard (i), msg-543 / ADR-2026-06-03-17 / Tier-C msg-553/557): a
``NEXT:`` to the **implementer** from any non-human author (the proposer or — crucially — an in-band
design-time naysayer) would let an un-reviewed, un-approved design reach code. The conductor
intercepts it and redirects to the human terminal (Obj2 consult → Tier-C decision). The implementer
may be directed by ① a human-authored Tier-C decide; ② the PR-gate REQUEST_CHANGES→fix relay
(PR-2b-2, verdict-driven, gated to its structural marker); or ③ when the project's loop control
state is ``run``, the **independent naysayer's** own proceed-handoff to the implementer — only the
naysayer may advance to code, so the proposer can never bypass an objection, and the next iteration
needs a fresh naysayer proceed after each implementation (the naysayer's handoff IS the latest
message, so a stale review cannot carry). The gate never trusts a non-human role assignment
otherwise (msg-552).

**Stamp gate (P-3, Tier-C msg-954 §2 / msg-970).** Both places that ask "has the independent
naysayer spoken?" — the Obj2 forced consult and carve-out ③ — used to answer from **authorship
alone**, which says nothing about whether the reviewer was the independent distribution. Since P-2
the naysayer adapter cannot spawn without a preflight that reads the gateway's own accounting row
back, and the dispatcher stamps that observation onto the post as the ``attest:`` line, so both
questions are now asked of the stamp (:meth:`Conductor._attested`). Un-attested, carve-out ③ is not
taken and the turn falls through to the human terminal — the pre-existing safe path.
**This is noise-reduction, not authentication**: the chatroom accepts any author with any body, so
the stamp is forgeable by anyone who can post (the same trust model :meth:`Conductor._is_human`
already documents for author names). It closes the ordinary un-attested case, not an adversarial
one, and the authoritative Tier-C guard is still the human's manual ``main`` merge.

This is a structural state machine invariant, not a prompt request: the
adapters are *also* taught to emit a ``NEXT:`` line
(:func:`~spirrow_mindwire.conductor.handoff.build_handoff_protocol_block`) so a cooperating loop
chains, but that prompt is advisory and the guards here are the enforcement.

Loop control (:mod:`spirrow_mindwire.conductor.control`): carve-out ③ used to be authorised by a
per-thread ``DELEGATE`` marker the human re-wrote every turn. It is now a **per-project, latching**
state read from conclair at the top of every round — ``run`` (③ open) / ``supervised`` (③ closed;
the pre-inversion behaviour) / ``hold`` (stop at this round boundary). Reading it per round rather
than once per run is what bounds how long a ``hold`` takes to land: one round, not one process
lifetime. A state that cannot be read is ``hold`` — the control plane being down must never hand
the loop autonomy it was not granted.

The conductor never reaches ``main`` (D-5): merge-to-main stays a human / Tier-C action,
structurally out of the loop.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import uuid
from collections import Counter
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, runtime_checkable

from ..clone_guard import DirtyCloneError, DirtyCloneReason
from ..clone_retreat_log import PendingNotice, load_pending_notice, mark_delivered
from ..config import DEFAULT_CONDUCTOR_MAX_ROUNDS, NaysayerGatingConfig
from ..decider.annotation import (
    ANNOTATING_TIERC_MODES,
    annotation_from_result,
    append_annotation,
)
from ..decider.etiquette_runner import DeliverySignal
from ..decider.etiquette_stage import EtiquetteDeps
from ..decider.hook import (
    Decider,
    ThreadMessage,
    is_tierc_entry,
    never_retry,
    run_proceed_veto_detail,
    run_tierc_hook,
)
from ..decider.questions import UNHELD_YES, HoldRef
from ..decider.result import DecisionResult
from ..decider.verdict import TierCV2Verdict, TierCVerdictKind
from ..exceptions import AdapterSpawnTimeoutError, SpawnRefusedBeforeStart
from ..gate_admission import (
    CAP_MERGE_UNKNOWN,
    COMPLETED,
    RED_CONCLUSIONS,
    AdmissionResult,
    GateAdmission,
    gate_admission,
    rollup_is_red,
)
from ..git_sync import GitSyncDeferredError, GitSyncParkError
from ..git_sync.notice import git_sync_park_event, render_git_sync_park_notice
from ..github.client import CheckRollup, CiState, PrRef, PrState, parse_pr_ref
from ..identity.claim_gate import (
    RECOVER_LIST_COMMAND,
    ClaimDecision,
    HeartbeatOutcome,
    HeartbeatSupervisor,
    HeldClaim,
    IdentityClaimGate,
    IdentityClaimLost,
    NoticeKind,
    NotStartedProof,
    held_notice_kind,
)
from ..identity.embodiment import blocked_embodiment, normalize_embodiment_table
from ..identity.normalize import normalize_identity_key
from ..lexora.hold import NaysayerBackendHeld
from ..magickit.client import McpToolCaller, ThreadResolvedError
from ..naysayer.review_rounds import render_review_round_line
from ..precedents import (
    PrecedentsInjector,
    PrecedentsMarker,
    PreparedPrecedents,
    SnapshotLoader,
    parse_precedents_marker,
    read_snapshot,
)
from ..relay.core import drop_relay_messages
from ..repo_projects import PrProject, RepoProjectMap
from ..routing import (
    GuardIClosure,
    GuardICondition,
    GuardIVerdict,
    carve_out_iii_admissible,
    diagnose_carve_out_iii,
    guard_proposer_to_implementer,
)
from ..source_marker import attestation_agrees, parse_attestation_marker
from ..thread_context import build_thread_context, with_appended_trigger
from ..tier_c_admission_gate import (
    ADMIT_LABELS,
    SECURITY_HOLD_HINT,
    SECURITY_HOLD_NO_VERDICT_HINT,
    AdmissionDecision,
    AdmissionVerdict,
    BounceReason,
)
from ..tier_c_decisions_log import (
    DECISION_LOG_AUTHOR_ROLES,
    EXTRACTED_KEY_KINDS,
    DecisionLineScan,
    append_log_entries,
    decision_log_entries,
    logged_decision_keys,
    missing_decision_entries,
    precedent_violation_entries,
    scan_decision_lines,
)
from ..tier_c_security_holds import SecurityHold, hold_release_ids, read_hold_answers
from ..turn_ref_snapshot import ContinuationScope
from ..value_objects import (
    ChatroomEvent,
    Event,
    EventType,
    HealthStatus,
    NewMessagePayload,
    Role,
    SessionHandle,
    ThreadRef,
)
from .continuation import (
    DEFAULT_CONTINUE_CAP,
    EMPTY_BODY_PLACEHOLDER,
    ContinuePlan,
    ContinueVerdict,
    Link,
    chain_count,
    continuation_admissible,
    find_continue_declaration,
    is_continue_relay_body,
    relay_chain_count,
    render_unpushed_notice,
)
from .continuation_ledger import AttemptOutcome, record_admitted, record_attempt
from .control import BASELINE_CONTROL_STATE, FAILSAFE_CONTROL_STATE, ControlState, LoopControl
from .disposition import StopClass, classify_stop
from .gate_records import (
    ADVISORY_PROMOTED_MERGE,
    ADVISORY_PROMOTED_MERGE_WAIT,
    CI_ROUTE_CI_RED,
    CI_ROUTE_CONFLICT,
    MERGE_SELF_INSTRUCTION,
    MERGE_WAIT_LINE,
    RECEIVING_TERMINAL,
    RELAY_AUTHOR,
    RelayRoute,
    advisory_promoted_route,
    advisory_promotion_route,
    ci_route_heads,
    is_merge_wait_relay,
    is_receiving_thread,
    mergeable_unknown_since,
    normalize_sha,
    render_admission_heading,
    render_admission_line,
    render_advisory_promoted_marker,
    render_ci_route_marker,
    render_merge_self_line,
    render_mergeable_unknown_marker,
    verdict_base,
    verdict_heads,
    verdict_heads_on_base,
)
from .gate_resume import (
    MergeFactsSource,
    PrHeadSource,
    ResumeCandidate,
    ResumeCheck,
    ResumeKind,
    ResumeOutcome,
    ReviewSource,
    find_triaged_relay,
    log_resume_check,
    resume_candidate,
    resume_trigger_body,
    verify_resume,
)
from .handoff import (
    HUMAN_TASK_FORM_EXAMPLE,
    HUMAN_TASK_KEYWORD,
    HUMAN_TOKEN,
    OPERATOR_TOKEN,
    STOP_DONE,
    Handoff,
    HandoffKind,
    HumanAsk,
    MismatchReason,
    OperatorFault,
    build_roster_notice,
    declares_no_tier_c,
    malformed_notice,
    next_participant_of,
    parse_next_token,
    posted_at_of,
    resolve_handoff,
    resolve_head_handoff,
    scope_fermi_handoff,
)
from .head_skip import stage1_skips
from .held_claim_notice import (
    ClaimTimeVerdict,
    NoticeRoute,
    claim_time_log_line,
    held_claims_log_line,
    plan_held_claims_notice,
    render_claim_time_notice,
    run_end_route,
)
from .human_identity import is_human_identity
from .retry_notice import RetryOf, retry_notice_for
from .roster import RoleResolutionError, derive_identity_by_role
from .run_budget import PHASE_PR_GATE, RunPhase, emit_budget_yield, enter_phase
from .session_board import (
    END_REASON_RUN_ENDED,
    ROW_OPEN_CLEANUP_INCOMPLETE,
    ROW_OPEN_END_UNCONFIRMED,
    ROW_OPEN_EXIT_UNCONFIRMED,
    ROW_OPEN_SPAWN_UNCONFIRMED,
    SessionBoard,
    SessionClaim,
)
from .spawn_refused import SpawnRefusedRecord, spawn_refused_record
from .spawn_timeout import (
    SPAWN_ATTEMPTS,
    SpawnGaveUp,
    emit_spawn_timeout,
    render_spawn_timeout_notice,
    spawn_timeout_event,
)
from .stall import StalledError, emit_stalled, is_stalled, render_stalled_notice, stalled_event
from .stand_down import (
    StandDownError,
    StandDownReason,
    UnresolvedItem,
    emit_stand_down,
    stand_down_event,
)
from .stop_marker import render_stop_marker
from .summon import (
    ActiveSummon,
    ResumeNotice,
    SummonReadKind,
    parse_active_summon,
    render_resume_notice,
    summon_yield_decision,
)
from .tier_c_segment import (
    AUTONOMOUS_LOOP_ROLES,
    SegmentScan,
    is_recorder,
    scan_tier_c_segment,
)
from .tierc_gate import (
    TierCGate,
    bounced_msg_id,
    is_bounce_notice,
    render_bounce_body,
    render_jev_bounce_body,
)

if TYPE_CHECKING:
    from ..naysayer.pr_review import PrReviewOutcome
    from ..ownership_push import RoutingPusher
    from ..secretary_shadow.stop_ledger import G3Result, StopLedger
    from ..secretary_shadow.turn_ledger import TurnLedger

logger = logging.getLogger(__name__)

#: The relay routes on which the conductor dispatches the implementer on the verdict relay
#: (T-gate-relay-routes-develop-approvals-to-human D4). Anything else — HUMAN, or a route this
#: build does not know (``_fire_pr_gate`` already maps a missing / foreign one to HUMAN) — stops.
_IMPLEMENTER_DISPATCH_ROUTES: frozenset[RelayRoute] = frozenset(
    {RelayRoute.IMPLEMENTER, RelayRoute.MERGE}
)


class _R6Route(StrEnum):
    """Where an R6 note sends the run (T-gate-advisory-approve-pr-review-rejected-by-r6 v0.2).

    ``HUMAN`` and ``MERGE_WAIT`` stop (the latter silently, in the merge-wait lane); ``MERGE``
    dispatches the implementer to merge, exactly as a MERGE-route verdict relay does.
    """

    HUMAN = "human"
    MERGE_WAIT = "merge_wait"
    MERGE = "merge"


# Single SOT in config.py so ConductorConfig.max_rounds and this ctor default cannot drift (D-2).
_DEFAULT_MAX_ROUNDS = DEFAULT_CONDUCTOR_MAX_ROUNDS

#: ``(author, role, scan, precedents marker)``: one message's decision lines, classified and
#: waiting to be written (T-discretion-precedents-inject-into-role-turns PR-2 added the marker).
_ClassifiedDecisions = tuple[str, Role, DecisionLineScan, PrecedentsMarker | None]
#: The login whose reviews count as the PR-gate's when a REQUEST_CHANGES relay is resumed
#: (:mod:`.gate_resume`). Read off the config default so a bare Conductor and the gate driver
#: agree; ``build_conductor`` passes ``[naysayer_gating].review_login``.
DEFAULT_REVIEW_LOGIN: str = NaysayerGatingConfig.model_fields["review_login"].default

#: The reserved author under which the conductor's guard-(i) redirect write-back is posted
#: (T-human-terminal-overuse D-1, Bohr msg-2540 § approved by Einstein msg-2539). When a non-human,
#: non-attested-naysayer author nominates the implementer, guard (i) redirects to the human
#: terminal and this relay writes ONE observation into the design thread so the head moves off the
#: rejected `NEXT: <implementer>` token. Without it, ``head_skip`` Stage 1 does not SKIP (that
#: stop-token set is a closed set of ``human`` / ``none``) and the sweep re-launches the same head
#: forever — measured 288 times across 5 threads before this landed (msg-2537 §4).
#:
#: DELIBERATELY DISTINCT FROM :data:`~.gate_records.RELAY_AUTHOR`. That relay author is the key
#: :func:`~.gate_records.ci_route_heads` and :func:`~.gate_records.verdict_heads` filter on
#: (``gate_records`` module docstring, "the two readers are deliberately restricted to messages
#: authored by the conductor's relay author"); reusing the same string here would silently mix
#: D-1 write-backs into that reader stream. Einstein's msg-2539 Objection 1 flagged the identity
#: registration side; the same fact keeps the two writers apart for the reader side too.
#:
#: Registered as ``kind=machine`` / ``legitimate=[]`` in ``spec/identity/legitimate_roles.yaml``
#: (I-6 invariant, msg-2540 §1-4: the loader hard-rejects ``kind=machine`` with a non-empty
#: legitimate list, so a route around the invariant is structurally impossible).
CONDUCTOR_RELAY_AUTHOR = "conductor-relay"

#: In-tick re-reads of the rollup while GitHub answers ``mergeable == UNKNOWN``
#: (T-ci-wait-misreads-conflicting-pr-as-no-ci v0.3 §1). Asking for ``mergeable`` is what makes
#: GitHub start computing it, and it normally settles within seconds, so most UNKNOWNs end
#: inside the tick and never reach R1e. At most two extra GraphQL reads, and only on UNKNOWN.
MERGEABLE_REREADS = 2
MERGEABLE_REREAD_DELAY_S = 2.0

GUARD_I_REDIRECT_TITLE = "Conductor stop — guard (i) redirect"
"""The first-line prefix of every guard-(i) redirect relay — how a reader (the read-only census,
``scripts/guard_i_latch_census.py``) recognises one without re-spelling the body."""


def _with_stop_marker(notice: str, event: Event) -> str:
    """``notice`` with ``event``'s stop marker inserted above its final line (the ``NEXT:``).

    The placement rule of :mod:`.stop_marker`: the marker on its own line, a blank line, then the
    unchanged final ``NEXT: human`` — so the line directly above ``NEXT:`` stays empty and the
    ``TIER-C:`` / ``STOP:`` readers see nothing there.
    """
    # Trailing newlines are dropped first so ``last`` is always the ``NEXT:`` line, never "".
    head, sep, last = notice.rstrip("\n").rpartition("\n")
    if not sep:
        return notice
    return f"{head}\n{render_stop_marker(event)}\n\n{last}"


def _operator_fault_notice(fault: OperatorFault) -> str:
    """The stand-down notice for a refused ``NEXT: operator`` (D6-prime and its msg-5428 revision).

    Each one carries the correct form verbatim, so a session that never saw the updated protocol
    can fix its handoff in one turn. The conflict notice teaches the Tier-C form instead: work the
    author declared Tier-C is never operator work.
    """
    if fault is OperatorFault.TIER_C_CONFLICT:
        cause = (
            "同じメッセージに `TIER-C:` 行があります。Tier-C を宣言した作業は手作業の依頼"
            f"(`{HUMAN_TASK_KEYWORD}:` 形式 / 旧 `NEXT: {OPERATOR_TOKEN}`) としては渡せません "
            "(protocol 違反: Tier-C を手作業として渡そうとした)。"
        )
        fix = (
            "次にやること: Tier-C の作業として、次の形で human に渡し直してください。\n\n"
            f"    TIER-C: <type>\n    NEXT: {HUMAN_TOKEN}"
        )
    else:
        if fault is OperatorFault.NO_TASK:
            cause = (
                f"作業を書いた `{HUMAN_TASK_KEYWORD}:` 行 (旧形式では `OPERATOR-TASK:` 行) が "
                "`NEXT:` の 2 行上にありません。"
            )
        else:
            cause = "`NEXT:` の直上の行が `TIER-C-CHECK: none` ではありません。"
        indented = "\n".join(f"    {line}" for line in HUMAN_TASK_FORM_EXAMPLE.splitlines())
        fix = (
            "次にやること: 作業が Tier-C のどの型にも当たらないなら、次の 3 行で書き直して"
            f"ください。当たる、または当たりうるなら `TIER-C: <type>` / `NEXT: {HUMAN_TOKEN}` "
            f"で渡してください。\n\n{indented}"
        )
    return (
        f"Conductor stand-down — 手作業の依頼 (`{HUMAN_TASK_KEYWORD}:` 形式 / 旧 "
        f"`NEXT: {OPERATOR_TOKEN}`) を受け付けませんでした\n\n"
        f"理由 (`{fault.value}`): {cause}\n\n"
        f"∴ 誰も spawn せず停止しました。{fix}\n\n"
        f"head が動くまでループは再開しません。\n\n"
        f"NEXT: {HUMAN_TOKEN}"
    )


#: Upper bound, in seconds, on how long :meth:`Conductor.run` waits for the session-board end
#: attempt of a run whose rounds raised (T-session-board-rows-leak-without-host-crash D-1;
#: T-naysayer-go-to-implementer-stalls-without-stop-record msg-13034 §1-5). Past it the wait is
#: abandoned, the claims still ``pending`` are reported as left open and the attempt is asked to
#: cancel. It bounds the wait only, not the attempt's lifetime nor the process exit.
BOARD_CLEANUP_TIMEOUT_S = 30.0
#: Upper bound of the one R-stop re-read after a stop (msg-13890 §1).
STOP_REREAD_TIMEOUT_S = 10.0

#: Why a ``pending`` claim was reported ``cleanup_incomplete`` (msg-13038 §1): how the end
#: attempt task ended as seen by the waiter. Written to the ``session_board.row_left_open`` log
#: line only; the :class:`RowOpenNotice` the sweep reads is unchanged.
CLEANUP_REASON_FAILED = "failed"
CLEANUP_REASON_CANCELLED = "cancelled"
CLEANUP_REASON_TIMEOUT = "timeout"
CLEANUP_REASON_INTERRUPTED = "interrupted"


class _CleanupClaimState(StrEnum):
    """Where one claim stands in the end attempt of a raised run (msg-13038 §1).

    ``SETTLED``: the row was ended. ``LEFT_OPEN_UNCONFIRMED``: the attempt left the row open and
    wrote #691's own record for it (``spawn_unconfirmed`` / ``exit_unconfirmed`` /
    ``end_unconfirmed``). ``PENDING``: neither — not reached yet, or its handling raised. Only
    the attempt writes these; only ``PENDING`` claims get ``cleanup_incomplete``, from the waiter.
    """

    PENDING = "pending"
    SETTLED = "settled"
    LEFT_OPEN_UNCONFIRMED = "left_open_unconfirmed"


@dataclass(frozen=True)
class _CleanupSnapshot:
    """What the end attempt of a raised run owns: claims, refused set and per-claim states.

    One value, so the attempt is either wholly on a snapshot (it reads ``claims`` /
    ``refused``, writes ``states`` and never touches live bookkeeping) or wholly on the live
    state — never a mix of the two (PR #727 gate round 2 advisory).
    """

    claims: dict[str, SessionClaim]
    refused: frozenset[str]
    states: dict[str, _CleanupClaimState]
    # T48 increment A2b-1b: the ``exit_confirmed`` each claim's end read, by identity. The run's
    # own dict object, so an attempt that ends after its run never writes a later run's record.
    exits: dict[str, bool | None]


class ConductorDispatcher(Protocol):
    """The slice of :class:`~spirrow_mindwire.dispatcher.core.Dispatcher` the conductor drives.

    The real ``Dispatcher`` satisfies this structurally; tests inject a scripted fake.
    """

    async def spawn_instance(
        self, thread_ref: ThreadRef, role: Role, instance_id: str
    ) -> SessionHandle: ...

    async def dispatch(self, handle: SessionHandle, event: ChatroomEvent) -> None: ...


@runtime_checkable
class BoardDispatcher(Protocol):
    """What the session board needs on top of :class:`ConductorDispatcher` (design v8).

    Required only when a ``session_board`` is wired; the real ``Dispatcher`` satisfies it.
    """

    def confirms_exit(self, role: Role) -> bool: ...

    async def spawn_instance(
        self,
        thread_ref: ThreadRef,
        role: Role,
        instance_id: str,
        *,
        cc_session_uuid: str | None = None,
    ) -> SessionHandle: ...

    async def halt(self, handle: SessionHandle) -> None: ...

    async def health(self, handle: SessionHandle) -> HealthStatus: ...


class PrGate(Protocol):
    """The orchestrator slice the conductor fires for the Tier B PR-gate (PR-2b-2).

    The real :class:`~spirrow_mindwire.orchestrator.PrReviewOrchestrator` satisfies this
    structurally; tests inject a fake. ``fire_pr_review`` runs the review synchronously
    (CI-gate → Gemini judge → GitHub submit), posts its critique to the
    ``T-pr-review-<repo>-<n>`` ledger thread **and** relays the verdict into ``design_thread``;
    the conductor routes by the returned verdict and dispatches on the returned relay message.
    """

    async def fire_pr_review(
        self, *, project: str, pr_ref: str, design_thread: str, implementer: str | None
    ) -> tuple[ThreadRef, PrReviewOutcome, dict[str, Any]]: ...


class CheckRollupSource(Protocol):
    """The one read pre-gate admission needs: the head's check rollup + its two clocks.

    The real :class:`~spirrow_mindwire.github.client.GitHubClient` satisfies this structurally.
    A ``None`` return means the rollup could not be READ — never "there are no checks" — and the
    conductor's fail direction for it is its pre-wiring behaviour (fire the gate), so a repo
    whose rollup is unreadable behaves exactly as it did before ``gate_admission`` was wired.

    Kept as a Protocol here rather than taking a ``GitHubClient`` so the conductor holds no
    HTTP dependency of its own and the admission path is drivable from a scripted fake, the same
    shape :class:`PrGate` already uses for the gate itself.
    """

    async def fetch_check_rollup(self, pr: PrRef) -> CheckRollup | None: ...


class PrStateSource(Protocol):
    """The one read the settled-PR check needs: the PR's lifecycle (REST ``GET /pulls/{n}``).

    T-merged-pr-fact-never-reaches-design-thread (Bohr msg-7560 v0.4 (b)). The real
    :class:`~spirrow_mindwire.github.client.GitHubClient` satisfies this structurally; its
    ``fetch_pr_state`` answers ``UNRESOLVABLE`` instead of raising, and the conductor also treats
    a raise as "could not read". Either way the PR_REVIEW branch carries on exactly as it did
    before this check existed (fail-closed to the pre-change path).
    """

    async def fetch_pr_state(self, pr: PrRef) -> PrState: ...


@dataclass(frozen=True)
class SpawnClaimRefused:
    """``Conductor._spawn`` returned this instead of a handle: the session board claim did not
    clear (duplicate, stale read, or a board fault), so nothing was spawned.

    T48 design v6 (msg-13874): when the identity claim gate refused instead, ``claim`` is
    ``None`` and ``identity_decision`` carries the gate's verdict."""

    claim: SessionClaim | None
    identity_decision: ClaimDecision | None = None


class StopReason(StrEnum):
    """Why a conductor run stopped (returned in :class:`ConductorOutcome`)."""

    HUMAN = "human"  # NEXT: human — Tier-C decision point
    SETTLED = "none"  # NEXT: none — thread settled
    NO_HANDOFF = "no_handoff_to_human"  # Obj3: missing / unparseable NEXT → human fallback
    NO_PROGRESS = "no_progress_to_human"  # dispatched role posted nothing new → human fallback
    # T-naysayer-go-to-implementer-stalls-without-stop-record (Bohr msg-11624 D1, msg-13034 §3,
    # go from Einstein): guard (i)'s Decider evaluated a design go and sends it to a person for
    # approval. Distinct from ``HUMAN`` so the material can carry it and magickit can route it as
    # ``go_gate_to_human`` ("承認待ち"). A stop at G1 keeps its G1 reason. Added on the receiving
    # side first (PR-A); nothing returns it until PR-B. Terminal in head_skip (pinned by
    # tests/test_stop_detail.py::test_go_gate_is_terminal_and_claim_refused_is_not).
    GO_GATE = "go_gate_to_human"
    # T-session-board-recover-without-claim-store (Bohr msg-11737 D-1, kept in msg-11741 and
    # approved by Einstein's review of v3): the session board claim did not clear (duplicate, stale
    # read or a board fault), so no role was spawned. Until then these stops were NO_PROGRESS, which
    # is terminal: the thread stayed parked after the blocking row was closed, because a terminal
    # stop is only lifted when the head moves. Whether a claim clears is decided by the board, not
    # by the head, so this reason is not in head_skip's TERMINAL_STOP_REASONS (pinned by
    # tests/test_claim_refused_stop.py::test_claim_refused_is_not_terminal) and its launch is not
    # counted by the stall watchdog (pinned by
    # tests/test_claim_refused_stop.py::test_claim_refused_launch_is_not_counted_toward_stall). The
    # stop line carries ``claim_verdict=`` and, on a duplicate, ``claim_holder=``.
    CLAIM_REFUSED = "claim_refused"
    # The head's handoff names its own author (``author == next``). Design §6.1: this used to be
    # discovered one layer down, in the adapter's ``deliver_event`` self-filter, which returned in
    # silence — the session was spawned, ``query()`` never ran, no reply was posted, and the round
    # ended on NO_PROGRESS. Measured on two threads that sat that way for days at one retry per
    # hour. Detecting it in ``_route`` means the spawn never happens and the stop names its cause.
    SELF_HANDOFF = "self_handoff_to_human"
    # T42 generic stall watchdog (:mod:`.stall`): the sweep has launched this same head
    # ``STALL_THRESHOLD`` times in a row and nothing was posted. Not spawned; a STALLED notice
    # ending ``NEXT: human`` is posted and the run exits 0 (msg-4569). In head_skip's
    # TERMINAL_STOP_REASONS (this head goes nowhere if re-run; that set is the only list of such
    # reasons).
    STALLED = "stalled_to_human"
    # T-preflight-failure-counts-toward-stall (design v3 D-1'', Bohr msg-9812): the preflight
    # refused the run before any role was spawned. The conductor never stops with this value —
    # the daemon exits PREFLIGHT_REFUSED_EXIT_CODE (13) — but the sweep names the stop with it, so
    # the operator's notice reads "the role was not started" instead of STALLED's "launched and
    # posted nothing" (msg-9782 §1). Listed here so StopReason.ps1's phrase map stays a subset of
    # this enum. Not terminal: the refused launch is reverted, the head is retried next tick.
    PREFLIGHT_REFUSED = "preflight_refused"
    ROUND_CAP = "round_cap"  # runaway backstop
    EMPTY = "empty_thread"  # the thread has no messages to act on
    HOLD = "hold"  # the project's loop control state is `hold` (or could not be read)
    # Pre-gate admission (design v0.3.1 §5.2A, R1a / R2) said DEFER: CI on the PR head has not
    # concluded and the wait budget has not run out. Deliberately NOT `HUMAN` — nobody is
    # summoned and nothing is posted (deferrals write no record, §5.2A.5), because the answer to
    # "is CI finished yet" is not a question worth stopping a person for. The next scheduled
    # tick re-reads the same handoff and re-derives admission from the fresh rollup; the wait is
    # therefore held by GitHub's state, not by a mindwire-side timer (§A-2 statelessness).
    CI_WAIT = "ci_wait"
    # Gate resume (T-sweep-starves-deep-candidates, Bohr msg-6318): the head is a PR-gate post
    # that would resume the implementer, but GitHub could not be read (UNAVAILABLE) or the PR's
    # head has moved past the post (STALE). Nothing is posted and nobody is summoned; the next
    # tick launches the same head again. Not terminal (head_skip treats it like ``ci_wait``): the
    # bound is the stall watchdog, which stands the third same-head launch down with a notice.
    RESUME_RETRY = "resume_retry"
    # Gate-only slice (T-sweep-starves-deep-candidates PR-B, Bohr msg-6313 §1' / msg-6316): a
    # gate-lane run (``--gate-only``) posted its RC relay or R4 ci-route and stopped right before
    # spawning the implementer. The post stays the unprocessed head, so the next tick decides it
    # ``LAUNCH lane=role`` and the gate resume (:mod:`.gate_resume`) picks it up there, at the back
    # of the fair role queue. Like ``ci_wait``: not terminal, posts nothing of its own, notifies
    # nobody. Deliberately not ``ROUND_CAP``, which is the runaway backstop and means something
    # else.
    SLICE_END = "slice_end"
    # T-run-budget-exhausted-by-chain-dispatches-new-turn (Bohr msg-9835 D1', endorsed by Einstein
    # msg-9838): the run's remaining wall-clock budget was below the reserve of the turn about to
    # start (checked right before the role's ``query`` / before the PR gate fires). Nothing is
    # dispatched and nothing is posted by this stop, so the head that asked for the turn is still
    # the head and the next tick starts it with a full budget. Like ``slice_end``: not terminal,
    # notifies nobody; a head that keeps yielding is bounded by the stall watchdog.
    BUDGET_YIELD = "budget_yield"
    # T-secretary-guard-carveout round 18 (Bohr msg-13435 §1, endorsed by Einstein msg-13436): the
    # turn ledger could not save the role turn's ``launch_attempt`` row, so the turn was not
    # started. Like ``budget_yield``: nothing is dispatched or posted, the head is unchanged and
    # the next tick re-runs it; a head that keeps yielding is bounded by the stall watchdog.
    LEDGER_YIELD = "ledger_yield"
    # Same thread (msg-9837 D3''): the budget expired while the run was in a phase that wrote
    # nothing outside and had no post in flight (``run_budget.AUTO_RESUME_PHASES``). Returned by
    # ``loop_runner.run_conductor``, never by :meth:`Conductor.run`. No notice; the head is
    # unchanged and the next tick re-runs it; bounded by the stall watchdog.
    BUDGET_CUT = "budget_cut"
    # The PR-gate APPROVEd a PR whose merge is the human's (base=main). Not a decision: opening the
    # PR already asked for the merge, and the merge-wait PR list carries it (Takahito, msg-4361
    # "main へのマージは判断点から外す"; restated 2026-10-03). The relay ends ``NEXT: human`` so
    # head_skip parks the thread and 1b (pr_event_advance) resumes it once the PR is merged or
    # closed; this reason keeps the sweep from notifying and from pushing a decision card.
    MERGE_WAIT = "merge_wait"
    # A well-formed ``NEXT: operator`` (T-next-operator-is-silent, Bohr msg-5930 D1 / msg-5934):
    # work by hand, NOT a decision. Kept apart from ``HUMAN`` so the ledger line and the
    # notification stop calling it "判断待ち", and so the ``StopReason.HUMAN`` consumers (the
    # Tier-C admission gate, spawn_timeout, the guard-(i) write-back) never read it as one. Like
    # every ``conductor stopped:`` line, its line carries only closed vocabulary — the task text
    # stays in the head and reaches the operator through ``parked_lane`` (D2', msg-5932).
    OPERATOR_WORK = "operator_work_to_human"
    # An adapter's ``deliver_event`` raised (T-successful-turn-quarantined-on-sdk-lifecycle-failure,
    # Bohr msg-4440 D-1''). NEVER returned from :meth:`Conductor.run` and never logged by the
    # conductor: the exception propagates unchanged, and ``loop_runner.main`` is the single place
    # that prints the ``conductor stopped: reason=adapter_error …`` line, reading the state the
    # conductor left in :class:`ConductorStopSlot`.
    ADAPTER_ERROR = "adapter_error"
    # T-human-call-priority-interrupt (Bohr msg-6743 §3 / msg-6755 v1.6 §4): an active Summon
    # covers this thread (same project, or its project owns the repository this run writes to) and
    # this thread is not that Summon — or is a later one in the ``(since, thread_id)`` order. Read
    # at the round boundary, after the handoff of the previous round was posted, so stopping here
    # is safe. Not terminal: like ``hold`` the head is still live, nothing is posted, nobody is
    # notified, and the sweep relaunches the thread once the Summon is gone. The stop line carries
    # ``yield_to=<thread_id>`` so the sweep can record whom it yielded to (I-SY1 / I-SY2).
    SUMMON_YIELD = "summon_yield"
    # T-merged-pr-fact-never-reaches-design-thread (Bohr msg-7560 v0.4 (b)): the head is a
    # ``NEXT: pr-review <ref>`` but GitHub says that PR is already merged or closed. The fact was
    # posted under ``pr-event-relay`` (the text 1b writes, from the shared
    # :func:`~spirrow_mindwire.pr_event_advance.decide.lifecycle_post`) and its ``NEXT:`` — none,
    # the proposer, or the 3-line operator form — is the new head. The gate was not fired, and
    # this stop notifies nobody: the post's own ``NEXT:`` is the hand-off.
    # Also the stop of a gate resume whose MERGE relay's PR is ALREADY_MERGED at the reviewed head
    # (T-guard-i-blocks-post-merge-readonly-checks, msg-11392 Obj-1-3): same author, same shape —
    # a fact posted under ``pr-event-relay`` whose ``NEXT:`` is the proposer (or the operator form).
    PR_SETTLED = "pr_settled"
    # T-done-disposition-auto-close (design v2.4 msg-8185, boundary 2): the head is written in a
    # terminal form (``STOP: done`` / ``BLOCKED-ON:``) that was refused — broken, contradicting its
    # field, or well-formed while the forms are not yet accepted (``handoff.ACCEPT_NEW_FORMS``).
    # Nothing is spawned, no naysayer is force-summoned, and a notice ending ``NEXT: human`` says
    # which rule refused it. Terminal in head_skip (the same head refuses the same way) and
    # notifying in StopReason.ps1: a refused stop must never be silent (msg-8172 §1). A head the
    # roster-free sweep parks as settled but the roster refuses never reaches the conductor; the
    # park-wake tick posts the same notice for it (park_wake/runner.py, PR #531 gate msg-8190).
    MALFORMED_HANDOFF = "malformed_handoff"
    # T-next-names-unspawnable-identity (Bohr msg-8709 PR-1, D2): the head's ``NEXT:`` names an
    # identity whose embodiment no adapter here can run (ADR-2026-09-14-21 D-2 / D-3 — Fermi is
    # the first such identity). Nobody is spawned and a notice ending ``NEXT: human`` says so. Kept
    # apart from ``HUMAN`` because it is not a decision: the request was never delivered, and the
    # notification must say that and name the target instead of "判断待ち". The stop line carries
    # ``blocked_target=<ADR-11 partition key>`` after ``last_msg=`` so the sweep can put the name
    # in that notification.
    UNSPAWNABLE_TARGET = "unspawnable_target_to_human"


class SummonOwnerSource(Protocol):
    """The owning project's ``loop_control_get``, raw (:meth:`.control.LoopControlReader.fetch`).

    Raw, because the owner read fails differently from the own read: unreachable is fail-open
    (``None`` here), and only a malformed ``active_summon`` stops the run (v1 / v1.1).
    """

    async def fetch(self) -> Any | None: ...


@dataclass(frozen=True)
class ConductorOutcome:
    """The result of a :meth:`Conductor.run` — for logging and the daemon's stop handling."""

    rounds: int
    stop_reason: StopReason
    last_msg_id: str | None
    forced_naysayer_turns: int
    # Shadow / observability: forced consults on a NON-explicit-human terminal (a guard-(i)
    # design→implement redirect or an ABSENT / Q-A turn) — exactly the ones that the cost lever
    # ``force_naysayer_only_on_explicit_human`` would drop. With that lever off (default) this
    # is the counterfactual saving; with it on it is ~0 (those consults no longer fire). Counted.
    forced_naysayer_turns_saveable: int = 0


@dataclass(frozen=True, kw_only=True)
class ConductorStopSnapshot:
    """The conductor's state at the moment a dispatch raised (Bohr msg-4440 D-1'').

    ``rounds`` is the number of rounds COMPLETED before the raising one (the ``round_index`` of
    the raising round — same counting :meth:`Conductor._stop` uses), ``last_msg_id`` the head the
    raising dispatch was delivering, ``error_code`` never empty (see :func:`adapter_error_code`).
    """

    rounds: int
    last_msg_id: str | None
    forced: int
    forced_saveable: int
    error_code: str
    # Summon (v1.4): a resume notice already sent earlier in this run is still reported on the
    # adapter-error stop line, so the sweep does not deliver it twice.
    resume_notice_delivered: bool = False


@dataclass
class ConductorStopSlot:
    """A mutable side channel the composition root hands the conductor (Bohr msg-4440 D-1'').

    Exists so the exception that escapes :meth:`Conductor.run` is never touched: attaching the
    snapshot to the exception can fail (``__slots__``), and wrapping it would break the
    type-based ``except EnvironmentTerminalError`` routing in ``loop_runner.main`` (exit=2).
    Writing a field of an object we own cannot fail either way.
    """

    snapshot: ConductorStopSnapshot | None = None
    # T-naysayer-attestation-preflight-counts-toward-stall (Bohr msg-10333 v2.1 D-1''): written by
    # :meth:`Conductor._spawn` when a spawn was refused before start AND no role had been spawned
    # earlier in this run. ``loop_runner.main`` maps that run to exit 15 (see
    # :mod:`.spawn_refused`); never written together with ``snapshot`` (a snapshot needs a
    # dispatch, a dispatch needs a spawned role).
    spawn_refused: SpawnRefusedRecord | None = None
    # T-transient-naysayer-502-should-not-quarantine D-2 (v2.1): the ``NaysayerBackendHeld`` object
    # a naysayer spawn, dispatch or PR-gate raised, recorded before it propagates unchanged.
    # ``loop_runner.main`` exits 16 only when the exception ending the run IS this object
    # (identity, no ``__cause__`` / ``__context__`` walk); anything else stays exit 1.
    naysayer_held: NaysayerBackendHeld | None = None


def adapter_error_code(exc: BaseException) -> str:
    """Name the failure for ``error_code=``: the adapter's ``.code`` if usable, else the class name.

    Never empty and never raises. ``.code`` is used only when it is a non-empty ``str`` with no
    whitespace — the wrapper parses ``error_code=`` as a run of non-whitespace, so a code with a
    space would be truncated, and a non-string ``.code`` (an HTTP status, ``SystemExit``'s int) is
    not an adapter error code. A ``.code`` property that itself raises falls back to the class
    name (msg-4440).

    The attribute is declared on :class:`~spirrow_mindwire.exceptions.AdapterDeliveryError`
    (``code: str | None = None``), so an adapter's delivery failure has it by contract. The read
    below stays dynamic because a dispatch can raise anything, not only a delivery error.
    """
    try:
        code = getattr(exc, "code", None)
    except Exception:
        code = None
    if isinstance(code, str) and code and not any(ch.isspace() for ch in code):
        return code
    return type(exc).__name__


@dataclass(frozen=True, kw_only=True, slots=True)
class RouteDecision:
    """What :meth:`Conductor._route` decided for one head (human msg-4285, Einstein msg-4281).

    A keyword-only dataclass rather than a bare tuple or a ``NamedTuple``: ``is_forced`` /
    ``is_saveable`` / ``spawn_blocked`` are three adjacent bools, and a positional form lets a
    transposition pass the type checker. ``kw_only`` makes every construction name its fields and a
    dataclass is not iterable, so a caller cannot unpack it positionally either — the transposition
    is ruled out by structure, not only by a test. Every field is required so each exit of
    ``_route`` states all six values instead of inheriting a silent default.

    Exactly one of ``target_role`` / ``stop_reason`` is set. The meaning of each flag is documented
    on :meth:`Conductor._route`.
    """

    target_role: Role | None
    target_identity: str
    is_forced: bool
    is_saveable: bool
    spawn_blocked: bool
    stop_reason: StopReason | None


def _resume_cause(check: ResumeCheck) -> str:
    """The STALLED notice's ``cause`` for a gate-resume check (Bohr msg-7563 修正 3).

    ``outcome=<o> detail=<d>``; :func:`.stall.sanitize_cause` makes it one code-span-safe line.
    """
    return f"outcome={check.outcome.value} detail={check.detail}"


class Conductor:
    """Serial, NEXT-driven driver for one design thread (the autonomous relay, msg-520)."""

    def __init__(
        self,
        *,
        mcp: McpToolCaller,
        dispatcher: ConductorDispatcher,
        thread_ref: ThreadRef,
        roster: Mapping[str, Role],
        naysayer_identity: str,
        max_rounds: int = _DEFAULT_MAX_ROUNDS,
        naysayer_role: Role = Role.NAYSAYER,
        implementer_role: Role = Role.IMPLEMENTER,
        human_identity: str = HUMAN_TOKEN,
        tier_c_recorders: Collection[str] = (),
        orchestrator: PrGate | None = None,
        force_naysayer_only_on_explicit_human: bool = False,
        control: LoopControl | None = None,
        rollup_source: CheckRollupSource | None = None,
        review_source: ReviewSource | None = None,
        head_source: PrHeadSource | None = None,
        merge_source: MergeFactsSource | None = None,
        pr_state_source: PrStateSource | None = None,
        repo_projects: Callable[[], RepoProjectMap] | None = None,
        review_login: str = DEFAULT_REVIEW_LOGIN,
        identity_embodiment: Mapping[str, str] | None = None,
        decider: Decider | None = None,
        stop_slot: ConductorStopSlot | None = None,
        launches_same_head: int = 0,
        launch_head_msg_id: str | None = None,
        tierc_gate: TierCGate | None = None,
        etiquette_mode: str = "off",
        etiquette_deps: Callable[[], EtiquetteDeps | None] | None = None,
        tierc_annotations_path: Path | None = None,
        retry_of: RetryOf | None = None,
        decisions_log_path: Path | None = None,
        run_phase: RunPhase | None = None,
        turn_ledger: TurnLedger | None = None,
        stop_ledger: StopLedger | None = None,
        gate_only: bool = False,
        summon_owner_project: str | None = None,
        summon_owner_control: SummonOwnerSource | None = None,
        resume_notice: ResumeNotice | None = None,
        continue_cap: int = DEFAULT_CONTINUE_CAP,
        continuation_clone_check: Callable[[ContinuationScope], None] | None = None,
        slot_continuation_check: Callable[[], None] | None = None,
        continuation_ledger_path: Path | None = None,
        conditional_proceed_notice: str | None = None,
        clone_retreat_log_path: Path | None = None,
        references_index_path: Path | None = None,
        session_board: SessionBoard | None = None,
        identity_claim_gate: IdentityClaimGate | None = None,
        identity_claim_executor: str = "local",
        precedents_injector: PrecedentsInjector | None = None,
        ownership_pusher: RoutingPusher | None = None,
    ) -> None:
        if max_rounds < 1:
            raise ValueError("max_rounds must be >= 1")
        if not naysayer_identity.strip():
            raise ValueError("naysayer_identity must be non-empty (it authors a forced review)")
        if roster_role(roster, naysayer_identity) is not naysayer_role:
            raise ValueError(
                f"naysayer_identity {naysayer_identity!r} must map to role {naysayer_role.value!r} "
                f"in the roster: Obj2 recognises a forced naysayer turn by this mapping, so a "
                f"mismatch would force a naysayer every round to ROUND_CAP (Tier B msg-529)"
            )
        self._mcp = mcp
        self._dispatcher = dispatcher
        # T-naysayer-conditional-proceed-on-small-fixmin (PR 2): the notice offering the
        # naysayer its conditional exit, built by the caller only when this project's setting is
        # ``issuing`` (``handoff.conditional_proceed_notice``). Prompt content only: it rides on
        # naysayer dispatches and is read by nothing that routes (D1, msg-7950).
        self._conditional_proceed_notice = conditional_proceed_notice
        # T-implementer-self-continuation (Bohr msg-7881 / msg-7887): the per-chain CONTINUE cap and
        # the clone check of condition 4. The check raises DirtyCloneError (CloneGuard.check +
        # check_pushed). ``None`` = not wired: fail-closed, every continuation is refused.
        # It receives the :class:`ContinuationScope` of the CONTINUE turn (the trigger message that
        # launched it), so ``check_pushed`` can judge only what that turn changed
        # (T-check-pushed-misreads-narrow-fetch-refspec-and-stale-branches D-2' 2).
        if continue_cap < 0:
            raise ValueError("continue_cap must be >= 0")
        self._continue_cap = continue_cap
        self._continuation_clone_check = continuation_clone_check
        # T-ephemeral-impl-clone-slot-per-thread A4 (msg-9400 §3-§4): in slot mode the clone check
        # above is not wired (the next tick's slot is not the CONTINUE turn's clone) and this
        # check judges instead, from the ledger and the lease file; it raises
        # :class:`~spirrow_mindwire.slot_continuation.SlotContinuationRefused`. It is skipped for
        # a CONTINUE posted in this run (``_implementer_dispatched_in_run``): this run still
        # holds that turn's slot, so the next turn works in the same clone and the turn end that
        # follows saves both.
        self._slot_continuation_check = slot_continuation_check
        self._implementer_dispatched_in_run = False
        # D-3 (PR-2, msg-7973 Obj-1-2): the continuation ledger. ``None`` = not recorded; the
        # routing is identical either way (see :mod:`.continuation_ledger`).
        self._continuation_ledger_path = continuation_ledger_path
        # T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-1b (v1.7): the clone-retreat record.
        # Read only by ``_dispatch_recording``, for the first implementer dispatch of the run; the
        # routing never reads it. ``None`` = not wired: no notice, the prompt is unchanged.
        self._clone_retreat_log_path = clone_retreat_log_path
        # T-thread-relations-unused-so-parallel-rule-cannot-be-checked D-2: the per-tick index of
        # cross-thread references. Prompt content only; nothing routes on it. ``None`` = not wired.
        self._references_index_path = references_index_path
        # T-discretion-precedents-inject-into-role-turns D-1: read and checked once per dispatched
        # turn (never cached across turns, so a withdrawal reaches the next turn that starts).
        # Prompt content and a post marker only; nothing routes on it. ``None`` = not wired: no
        # block, no marker, no log row.
        self._precedents_injector = precedents_injector
        self._clone_retreat_checked = False
        # T-dirty-clone-check-disagreement (PR #590 gate Obj-3): the unpushed notice for a
        # re-admitted relay, attached to the next implementer dispatch and cleared once sent.
        self._unpushed_dispatch_notice: str | None = None
        # Set by ``_route`` on an admitted / capped CONTINUE; consumed by ``run`` right after.
        self._continuation: tuple[ContinueVerdict, ContinuePlan] | None = None
        self._thread_ref = thread_ref
        # B5 (T-conductor-pushes-ownership-evidence): one single ownership PUT per routed head.
        # ``None`` (the default) sends nothing. The caller builds one pusher per conductor
        # run, so its stop-after-first-failure state lasts one conductor run.
        self._ownership_pusher = ownership_pusher
        # The tags of the last ``chatroom_get_thread`` read (None until one succeeds or when
        # the response carries none) — handed to every event for the naysayer's N-3 routing.
        self._thread_tags: tuple[str, ...] | None = None
        # ``thread.owner`` of the same read (None until one succeeds or when it carries none):
        # the D2 scope of ``NEXT: Fermi`` (:func:`.handoff.scope_fermi_handoff`).
        self._thread_owner: str | None = None
        self._roster = dict(roster)
        self._naysayer_identity = naysayer_identity
        self._max_rounds = max_rounds
        self._naysayer_role = naysayer_role
        # guard (i): the role whose direct handoff from a proposer is gated behind Tier-C, and the
        # author identity that counts as the human (Tier-C decide). ``human_identity``
        # defaults to the reserved ``human`` persona (the conventional Tier-C author); an empty
        # value disables the carve-out (fail-safe — every design→implement handoff hard-rejects).
        self._implementer_role = implementer_role
        self._human_identity = human_identity
        # G1 discharge (T-guard-i-latches-on-discharged-tierc-line, Bohr msg-7202 §2 (a)): the
        # authors whose ``TIER-C-RESOLVED:`` lines may discharge a named Tier-C declaration — the
        # people who record a human decision given outside the chatroom (operator / Fermi). Empty
        # (the default) = no discharge path, the pre-change G1. A recorder that holds a loop role
        # (:data:`.tier_c_segment.AUTONOMOUS_LOOP_ROLES`) in THIS roster is not refused here — that
        # would take the daemon down over one project's roster (Einstein msg-7208 BLOCKING); its
        # lines are ignored at runtime, per thread (msg-7209 / msg-7211), and the overlap is
        # logged once as a WARNING so the operator sees it before a resolution silently fails.
        self._tier_c_recorders = tuple(r.strip() for r in tier_c_recorders if r.strip())
        overlap = sorted(
            f"{persona}={role.value}"
            for persona, role in self._roster.items()
            if role in AUTONOMOUS_LOOP_ROLES and is_recorder(persona, self._tier_c_recorders)
        )
        if overlap:
            logger.warning(
                "tier_c_recorders overlap loop roles in this roster: %s — their TIER-C-RESOLVED "
                "lines are ignored in this thread (recorder_holds_loop_role)",
                ", ".join(overlap),
            )
        # PR-gate (PR-2b-2): the orchestrator that fires the Tier B independent naysayer review on a
        # ``NEXT: pr-review <ref>``, and the implementer dispatched to fix a REQUEST_CHANGES. A
        # ``None`` orchestrator / a roster without exactly one implementer disables the gate path
        # (a pr-review sentinel then routes to the human, fail-safe).
        self._orchestrator = orchestrator
        # Pre-gate CI-wait admission (design v0.3.1 §5.2A / RES-WIRING). ``None`` disables
        # admission entirely and the PR-gate path is byte-for-byte its pre-wiring self: every
        # ``NEXT: pr-review`` fires the gate immediately. That is also the fail direction when a
        # source IS wired but cannot read (see ``_admit``), so "admission is off" and "admission
        # could not see" produce the same, already-shipped behaviour rather than two new ones.
        self._rollup_source = rollup_source
        #: (pr slug, base) read by R6 in ``_admit`` this run; reused so one run reads it once.
        self._admitted_base: tuple[str, str | None] | None = None
        # Gate resume (:mod:`.gate_resume`, msg-6316 / msg-6318): the reviews read that checks a
        # REQUEST_CHANGES relay left at the head, and the login whose reviews count as the gate's.
        # ``None`` makes every RC resume CONTRADICTED (fall through to ``_route``), never VERIFIED.
        self._review_source = review_source
        # The RC resume's PR-head read (REST ``GET /pulls/{n}``), kept off the rollup because a
        # fine-grained PAT is refused the rollup's GraphQL contexts on a private repo
        # (T-gate-resume-private-repo-pat-forbidden-stalls, Bohr msg-7563 修正 1). ``None`` makes
        # every RC resume CONTRADICTED, like a missing review source.
        self._head_source = head_source
        # The MERGE resume's PR + CI read (T-guard-i-blocks-post-merge-readonly-checks, Bohr
        # msg-11390 案 A / msg-11392). ``None`` makes every MERGE resume CONTRADICTED (guard (i) →
        # human, the pre-change path) and keeps a MERGE relay out of the gate-only slice
        # (pinned: tests/test_gate_resume_merge.py::test_contradicted_or_unwired_falls_through_to_
        # guard_i, ::test_gate_only_slices_a_merge_relay_only_when_the_merge_source_is_wired).
        self._merge_source = merge_source
        # Settled-PR check (T-merged-pr-fact-never-reaches-design-thread, Bohr msg-7560 v0.4 (b)):
        # read before admission on every ``NEXT: pr-review``, so a merged / closed PR is reported
        # instead of re-gated. ``None`` (a bare Conductor) skips the check, as does a failed read.
        self._pr_state_source = pr_state_source
        # T-gate-fires-on-pr-open (msg-8030 / msg-8032 / msg-8034): ``clones`` read at the
        # settled-PR check, so an unqualified ``Closes-thread:`` is resolved against the PR's own
        # repo. ``None`` (tests, library callers) resolves nothing: a bare id then never closes.
        self._repo_projects = repo_projects
        self._review_login = review_login
        # Gate-only slice (T-sweep-starves-deep-candidates PR-B, msg-6313 §1' / msg-6316). Set only
        # by the sweep's gate-lane launch (``--gate-only``); a hand run and a role-lane launch keep
        # ``False`` and run as before. See :meth:`_slices_before_implementer` for when it applies.
        self._gate_only = gate_only
        # ADR-2026-09-14-21 D-2 / D-3: identities the conductor must NOT spawn, by embodiment.
        # Merged over the ADR's shipped default (Fermi = web_ai_chat) so a loop host that never
        # wrote the config line still refuses to spawn-attempt a web identity. An identity absent
        # from the table is spawnable — the roster is already the operator's statement that these
        # personas are driven from here (see :mod:`..identity.embodiment`).
        self._embodiments = normalize_embodiment_table(identity_embodiment)
        # Cost lever (default off = baseline Obj2): force the naysayer consult only on an explicit
        # ``NEXT: human`` (real Tier-C handoff), not on a guard-(i) redirect or an ABSENT / Q-A
        # un-routed turn. Narrows WHICH terminals force a consult; the per-segment single-consult
        # bound (``_naysayer_consulted``) is unchanged. Trims redundant design-loop naysayer calls.
        self._force_only_on_explicit_human = force_naysayer_only_on_explicit_human
        # Tier-C Decider (T-decider-conductor-hook step 2). ``None`` = off (the default and the
        # pre-step-2 behaviour, byte-for-byte). When wired it is an OBSERVER: ``_decider_hook``
        # logs a decision on a proposer's own ``NEXT: human`` head — whether ``_route`` stopped it
        # or sent it to a forced naysayer consult — and never changes the routing decision
        # ``_route`` already made (D20 monotonicity).
        self._decider = decider
        # Tier-C admission gate, enforced (T-decider-conductor-hook DECIDED 2e-1b). ``None`` =
        # ``[tierc_gate] mode = "off"``: the gate stays compute-only inside the Decider hook and the
        # conductor behaves byte-for-byte as before. When set, a role-authored ``NEXT: human`` the
        # gate bounces goes back to its author (``_enforce_tierc_gate``) — the one sanctioned
        # exception to D20 monotonicity, bounded by RETRY / fail-open (see :mod:`.tierc_gate`).
        self._tierc_gate = tierc_gate
        # T-question-etiquette-obligations-and-jev step 2: ``[decider.tierc] etiquette`` and, when
        # supplied, a per-turn factory for this tick's EtiquetteDeps (canonical text, runner, pass
        # record). ``off`` passes nothing new to the hook, so the hook call is develop's
        # (tests/test_etiquette_conductor.py::test_conductor_off_passes_develop_call).
        self._etiquette_mode = etiquette_mode
        self._etiquette_deps = etiquette_deps
        # #799 Obj-1-3: one delivery signal per hook call, set once the Conductor has acted on
        # that call's decision (the next hook call, or the end of the run).
        self._etiquette_delivered: DeliverySignal | None = None
        # Jev annotation (DECIDED 2e-2). ``None`` = nothing written (a bare Conductor, or a Decider
        # that is off / shadow). Written by ``_annotate_tierc`` only for a head that stops at the
        # human; display only — nothing reads it back into a stop, notice or route (D20).
        self._tierc_annotations_path = tierc_annotations_path
        # §2.6 decision log extraction (T-tier-c-admission-gate U4a, msg-5655 / msg-5657). ``None``
        # = no extraction (a bare Conductor, e.g. in unit tests). Independent of ``tierc_gate`` on
        # purpose: the log records what the proposer / implementer chose, which is a different
        # fact from the gate's admit / bounce decisions, so it runs with the gate off as well.
        self._decisions_log_path = decisions_log_path
        # Decision lines that were seen but not logged, by cause (``malformed`` /
        # ``unattributed_author``). Counted, and each one logged at WARNING, so nothing is dropped
        # silently (msg-5655 / msg-5657). Read through :attr:`decision_log_counts`.
        self._decision_log_counts: Counter[str] = Counter()
        # Messages whose decision lines this instance has already classified. Every round re-reads
        # the whole thread; without this the ``malformed`` / ``unattributed_author`` counts and
        # their WARNINGs would repeat once per tick (PR #418 gate advisory). The log's own keys
        # (``logged_decision_keys``) stay as the cross-process guard for written entries; this set
        # only silences repeats within one process.
        self._decision_msgs_seen: set[str] = set()
        # Classified messages whose rows are not written yet, by msg_id. Retried on the next round
        # without classifying (and so counting / warning about) them again.
        self._decision_writes_pending: dict[str, _ClassifiedDecisions] = {}
        # Adapter-error side channel (Bohr msg-4440 D-1''). ``None`` = nobody reads it; the
        # dispatch still re-raises unchanged, so a bare Conductor behaves exactly as before.
        self._stop_slot = stop_slot
        # Whether any role was spawned in this run (Bohr msg-10333 v2.1 D-1''). Set only when
        # ``_spawn`` gets a handle back; a relay post is not a spawn (Obj-1-2). Read by ``_spawn``
        # to decide whether a refusal-before-start means "this run started no role at all".
        self._any_role_spawned = False
        # Whether a spawn attempt in this run timed out (PR #626 gate round 1, objection 1). A timed
        # out attempt may have created a process whose handle never came back, so after one the
        # run's start state is unknown and a later refusal can no longer prove "no role started".
        self._spawn_start_unknown = False
        # T42 stall watchdog input, handed down by the sweep (``--launches-same-head`` /
        # ``--launch-head-msg-id``). The defaults (0 / None) never stall, so a bare Conductor
        # and every caller that predates T42 behave exactly as before.
        self._launches_same_head = launches_same_head
        self._launch_head_msg_id = launch_head_msg_id
        # T-retry-once-before-quarantine D-4: the failed launch this run re-fires, handed down by
        # the sweep (``--retry-of``). ``None`` (the default) = not a retry; no prompt changes.
        # Read only by ``_dispatch_recording``, through :func:`.retry_notice.retry_notice_for`.
        self._retry_of = retry_of
        # Wall-clock budget (msg-5498 W-1): where the run is, for the ``phase`` field of
        # ``conductor.run_timeout``. ``None`` = nobody reads it (tests, library callers).
        self._run_phase = run_phase
        # Stage S turn ledger (T-secretary-guard-carveout round 17-18): when wired, a role turn is
        # dispatched only after its ``launch_attempt`` row was saved. ``None`` = not wired.
        self._turn_ledger = turn_ledger
        # Stage S stop ledger (msg-13483 / msg-13522): one R-stop row per ``_stop``. Observation
        # only — a failed row never changes the stop. ``None`` = not wired.
        self._stop_ledger = stop_ledger
        # ``(msg_id, content)`` of the head fetched in the current round (msg-13483 §2), kept only
        # when a stop ledger is wired and cleared at every round start (``_begin_round``). It is
        # hashed inside ``_record_stop_row``'s exception boundary, never on the routing path. A
        # stop uses it as the origin when its ``last_msg_id`` is that head (case 1) or a post the
        # conductor made in this round (case 2, the post is the stop post).
        self._stop_origin: tuple[str, str] | None = None
        # Ids of the posts the conductor made in the current round (its own relays and the PR
        # gate's relay), cleared at every round start. Ids only, never a hash of the sent body
        # (msg-13621 §1 (c)): a stop whose ``last_msg_id`` is one of them records it as the stop
        # post and the saved head as the origin.
        self._round_posts: set[str] = set()
        # Per-project loop control (Part C). ``None`` means no control plane was wired — NOT that
        # one was consulted and answered; the conductor then holds the pre-inversion
        # ``supervised`` baseline, so a bare Conductor never self-authorises code. The state is
        # re-read every round in ``run`` (see ``_read_control``); this is only the seed.
        self._control = control
        self._control_state: ControlState = BASELINE_CONTROL_STATE
        # Summon (T-human-call-priority-interrupt, v1.6 §4). The project owning the repository this
        # run writes to, handed down by the sweep (``--summon-owner-project``) only when it differs
        # from this thread's project, and the reader for its ``loop_control_get``. ``None`` = only
        # the own project's Summon is in scope. ``_summon_yield_to`` is set by ``_read_control``
        # each round: the Summon thread this run must yield to, or ``None``.
        self._summon_owner_project = summon_owner_project
        self._summon_owner_control = summon_owner_control
        self._summon_yield_to: str | None = None
        # Resume notice (v1.4 single lifecycle). Set when the sweep passed ``--resume-notice-*``:
        # this thread had yielded to a Summon. Attached to the FIRST role turn this run sends (with
        # its own wording when ``main`` did not move, PR-3), and ``_resume_notice_delivered`` is
        # raised once that turn was sent —
        # empty range or not — so the stop line says ``resume_notice=delivered`` and the sweep
        # clears its record. The conductor reads and writes no file for this (I-SY3).
        self._resume_notice = resume_notice
        self._resume_notice_delivered = False
        # Duplicate-dispatch detection (design v8, T-duplicate-dispatch-onto-one-thread-has-no-
        # detector). ``None`` = not wired: nothing is declared and spawning is as before. Only a
        # role whose adapter reports exit evidence takes part (``Dispatcher.confirms_exit``).
        # ``_board_claims`` holds the claim each participating identity was spawned under in
        # this run, for the ``run_ended`` declaration at the end of :meth:`run`.
        self._session_board = session_board
        # T48 identity exclusive claim (design v6, msg-13874). ``None`` or a disabled gate =
        # no claim tool is called and spawning is as before.
        self._identity_claim_gate = identity_claim_gate
        self._identity_claim_executor = identity_claim_executor
        self._board_claims: dict[str, SessionClaim] = {}
        # T48 increment A1: every identity claim taken in this run, by request id, with the
        # proof (if any) that nothing started under it. Read at run end (increment A2).
        self._held_claims: dict[str, HeldClaim] = {}
        # T48 increment C1: one heartbeat supervisor per held claim whose session was spawned,
        # by request id. Started in :meth:`_spawn`, stopped and awaited at run end by
        # :meth:`_stop_heartbeats` before any end-of-run notice or release.
        self._heartbeats: dict[str, HeartbeatSupervisor] = {}
        # T48 C1: the task the rounds run in while an identity claim gate is enabled, and the
        # request id of the first claim a heartbeat reported ``LOST`` for (set by
        # :meth:`_on_heartbeat_done`, read by :meth:`_run_rounds_watched`).
        self._rounds_task: asyncio.Future[ConductorOutcome] | None = None
        self._claim_lost: str | None = None
        # T48 increment A2b-1b: the identity each held claim was taken for (by request id), the
        # ``exit_confirmed`` the board end read for each identity, and the notice kind of each
        # held claim computed at run end. Read at run end (increment A2b-2). Read at e8696925 on
        # 2026-12-28 (msg-14759 advisory 1): an identity was spawned only while it had no session,
        # no code removed a session mid-run, and a spawn that returned no handle ended the run,
        # so one identity took at most one claim per run and a plain dict was enough.
        self._held_identities: dict[str, str] = {}
        self._run_exits: dict[str, bool | None] = {}
        self._held_claim_kinds: dict[str, NoticeKind] = {}
        # T48 increment A2b-1a: the msg id of the last role post this run itself caused, and the
        # head a role was last dispatched on with the identity it was dispatched to (``None`` once
        # that dispatch's reply was looked for). Run-scoped, not round-scoped: :meth:`_begin_round`
        # leaves them alone. Read at run end (increment A2b-2). See :meth:`_note_role_post`.
        self._last_role_post_id: str | None = None
        self._role_dispatch_head: str | None = None
        self._role_dispatch_identity: str | None = None
        # Identities whose spawn was refused before start on its first attempt: no process was
        # ever started under that claim, so its row can be ended without exit evidence.
        self._board_refused: set[str] = set()
        # End attempts of raised runs that have not finished yet: held strongly so a task whose
        # wait was abandoned is not garbage-collected mid-flight; each is removed by
        # :meth:`_abort_cleanup_done` (msg-13034 §1-1).
        self._abort_cleanup_tasks: set[asyncio.Task[None]] = set()
        self._board_dispatcher: BoardDispatcher | None = None
        if session_board is not None:
            if not isinstance(dispatcher, BoardDispatcher):
                raise ValueError(
                    "session_board needs a dispatcher with confirms_exit / halt / health "
                    "and a cc_session_uuid spawn"
                )
            self._board_dispatcher = dispatcher
        # D-4' G3 (veto form, msg-5219 / Bohr msg-5229 R3'): the Decider's veto answer for ONE
        # head, keyed by that head's msg id (``_prefetch_proceed_veto``) as
        # ``(head_id, vetoed, ask_score)``. ``_route`` is synchronous and the Decider is not, so
        # the answer is fetched before ``_route`` and read back through a thunk. An entry exists
        # only when the Decider was consulted (``backend=off`` included, recorded as not vetoed);
        # a missing or stale entry means it was NOT consulted for this head — an internal fault —
        # and reads as a veto (fail-closed, Einstein msg-5228 / msg-5230).
        self._proceed_veto: tuple[str, bool, float | None] | None = None
        # ``(head_id, matched_rule)`` of the same consult, for the R-stop row only (msg-13890 §2).
        self._g3_matched_rule: tuple[str, str | None] | None = None
        # The R-stop row built by ``_stop`` and written once by ``_finalize_stop_row`` after one
        # re-read (msg-13890 §1); ``None`` when there is no row waiting.
        self._pending_stop_row: dict[str, Any] | None = None
        #: Re-read tasks still running after a bounded wait gave up on them; held so they are
        #: not collected mid-flight, dropped by :meth:`_collect_stop_reread` when they end.
        self._stop_reread_tasks: set[asyncio.Future[Any]] = set()
        # Why G3 closed carve-out ③ on the last ``_route`` (``None`` = G3 did not close it); read
        # by the guard-(i) redirect notice so the human can tell a Jev veto from an internal fault.
        self._g3_close_reason: str | None = None
        # Head id for which the last ``_prefetch_proceed_veto`` passed its own target test (the
        # point where G3 is consulted), ``None`` when that test did not pass. Recorded only, for
        # the R-stop ``g3`` field (msg-13474 §2, Obj-20-2): it does not change routing.
        self._g3_on_path_head: str | None = None
        # Head id ``_g3_close_reason`` was set for by :meth:`_proceed_vetoed_for` (``None`` when
        # it is unset). Recorded only, so the R-stop ``g3`` field never pairs one head's cached
        # result with another head's close reason (PR #744 gate, Obj 1); cleared with
        # ``_proceed_veto`` at every prefetch and with ``_g3_close_reason`` at every ``_route``.
        self._g3_close_head: str | None = None
        # ``True`` once ``_prefetch_proceed_veto`` ran in the current round; cleared at every round
        # start, so a stop before this round's prefetch never reads an earlier round's G3 state
        # (Obj-21-1).
        self._g3_prefetched_this_round = False
        # Every OFFLINE condition that closed carve-out ③ on the last guard-(i) REDIRECT, plus the
        # G1 scan behind it (Bohr msg-7202 §2 (b) / msg-7204 B1); ``None`` when ``_route`` did not
        # redirect. Read by the redirect notice so it names what closed instead of "あるいは".
        self._guard_i_closures: tuple[GuardIClosure, ...] | None = None
        self._guard_i_scan: SegmentScan | None = None
        # The implementer persona is derived from the roster (the single source of truth for role
        # assignment) — not a ctor arg, which would risk disjoint state (Tier B msg-567 #2). The
        # resolver lives in :mod:`.roster` and is shared with the hand-run PR-gate driver so both
        # lanes read the same code against the same SOT
        # (T-hand-fired-gate-cannot-name-the-implementer msg-3885). The daemon's fail direction
        # here is fail-safe (``None`` → the RC→fix dispatch falls through to ``NEXT: human``,
        # byte-identical to the pre-refactor ``""`` sentinel); the hand-run driver's fail
        # direction is fail-loud (msg-3849). Scope fence: no ``logger.warning`` in this except —
        # that would be a conductor-side observability change, explicitly out of scope for this
        # fix (msg-3851 §Why the conductor swallows).
        try:
            self._implementer_identity: str | None = derive_identity_by_role(
                self._roster, self._implementer_role
            )
        except RoleResolutionError:
            self._implementer_identity = None
        # T-gate-fires-on-review-request v1.1 §A: a review-request receiving thread has no
        # implementer, whatever the (global) roster says, so no verdict, ci-route or gate resume
        # there can start a turn that pushes to a member's PR. Its gate posts settle instead of
        # handing to the human (:meth:`_gate_tail`, :meth:`_gate_stop_reason`).
        self._receiving_thread = is_receiving_thread(self._thread_ref.thread_id)
        if self._receiving_thread:
            self._implementer_identity = None

    async def run(self) -> ConductorOutcome:
        """Drive the thread turn-by-turn until a stop condition; return the outcome.

        The rounds are :meth:`_run_rounds`. When they return an outcome (any stop reason), each
        session this run claimed on the session board is halted, and its row is ended with
        ``run_ended`` only if the adapter then reports ``exit_confirmed is True`` (design v8
        §2-2). When the rounds raise or are cancelled, the same end is attempted in a separate
        task that ``run`` waits for at most :data:`BOARD_CLEANUP_TIMEOUT_S`, and the original
        exception object is re-raised (``raise orig``); a timeout, error or second cancel during
        that wait is logged and does not replace it (T-session-board-rows-leak-without-host-crash
        D-1; T-naysayer-go-to-implementer-stalls-without-stop-record msg-13038 §2). Either way
        every claimed row that was not confirmed ended is reported through
        :meth:`SessionBoard.report_row_open` (D-2). Pinned by
        tests/test_conductor_session_board_wiring.py::test_raised_run_ends_confirmed_and_reraises,
        ::test_cancelled_run_ends_and_reraises_cancel,
        ::test_cleanup_timeout_reports_and_reraises_original,
        ::test_cleanup_swallowing_cancel_does_not_hold_run and
        ::test_cancel_while_waiting_reraises_original_runtime_error.

        A turn the remaining budget cannot hold is not started (:class:`_BudgetYield`, raised from
        the one place each kind of turn is dispatched) and the run stops on
        :attr:`StopReason.BUDGET_YIELD` against the head that asked for it; that is an outcome, so
        the claimed sessions are ended as for any other stop.
        """
        sessions: dict[str, SessionHandle] = {}
        self._last_role_post_id = None
        self._role_dispatch_head = None
        self._role_dispatch_identity = None
        self._run_exits = {}
        self._held_claim_kinds = {}
        try:
            try:
                outcome = await self._run_rounds_watched(sessions)
            except _BudgetYield as y:
                outcome = self._stop(
                    y.rounds, StopReason.BUDGET_YIELD, y.last_msg_id, y.forced, y.forced_saveable
                )
            except _LedgerYield as y:
                outcome = self._stop(
                    y.rounds, StopReason.LEDGER_YIELD, y.last_msg_id, y.forced, y.forced_saveable
                )
        except BaseException as orig:
            self._release_etiquette_delivery(aborted=True)
            self._flush_stop_row_unread()
            try:
                await self._end_board_sessions_after_raise(sessions)
            except BaseException as cleanup_exc:
                # Belt and braces: nothing the end attempt raises replaces the run's own
                # exception (msg-13038 §2; PR #727 gate round 1, objection 1).
                logger.error(
                    "session_board.cleanup_raised thread=%s (%s)",
                    self._thread_ref.thread_id,
                    type(cleanup_exc).__name__,
                )
            await self._stop_heartbeats_keeping_failure()
            self._record_held_claim_kinds()
            # T48 A2b-2b-2 (raised end): only for an ``Exception``; a cancel or interrupt does
            # not wait on a read and a post. Nothing the notice raises, a cancel included,
            # replaces ``orig`` (tests/test_conductor_held_claim_notice_wiring.py::
            # test_raised_end_post_failure_keeps_original_exception and
            # test_raised_end_notice_raising_keeps_original_exception).
            if isinstance(orig, Exception):
                try:
                    await self._notify_held_claims()
                except BaseException as notice_exc:
                    logger.error(
                        "identity_claim.notice_failed thread=%s (%s)",
                        self._thread_ref.thread_id,
                        type(notice_exc).__name__,
                    )
            raise orig
        try:
            try:
                await self._end_board_sessions(sessions)
            except BaseException:
                # A board end that raises (or is cancelled) still stops every heartbeat; nothing
                # the stop raises replaces the board end's own failure. Pinned by tests/
                # test_conductor_heartbeat_wiring.py::test_board_end_failure_still_stops_heartbeat.
                await self._stop_heartbeats_keeping_failure()
                raise
            await self._stop_heartbeats()
            self._record_held_claim_kinds()
            # After the board end, so a slow or cancelled re-read cannot hold it (Obj-28-4).
            await self._finalize_stop_row()
            # T48 A2b-2b (normal end): after the stop row, so its re-read is not moved.
            await self._notify_held_claims()
        finally:
            # A board end that raises skips the re-read; the waiting row is still written, as
            # ``stop_read_failed`` (PR #758 gate round 1 Obj 1). A no-op once finalized. Pinned by
            # tests/test_conductor_stop_row.py::test_board_end_failure_still_writes_the_stop_row.
            self._flush_stop_row_unread()
            self._report_unresolved_claims()
            self._release_etiquette_delivery()
        return outcome

    async def _run_rounds_watched(self, sessions: dict[str, SessionHandle]) -> ConductorOutcome:
        """Run the rounds; with an enabled identity claim gate, in a task a confirmed loss cancels.

        T48 C1 (design v3 §2): a heartbeat loop never cancels anything itself. It ends with
        ``LOST``, and :meth:`_on_heartbeat_done` cancels the rounds task — the same cancellation
        the run's wall-clock budget uses, so the dispatch in flight stops as it does there. The
        cancel is then raised as :class:`IdentityClaimLost`, an ``Exception``, so the raised end
        (board end, heartbeat stop, held-claim notice) runs. A cancel of ``run()`` itself from
        outside stays a plain ``CancelledError``. With no enabled gate the rounds are awaited
        directly, exactly as before. Pinned by
        tests/test_conductor_heartbeat_wiring.py::test_lost_mid_run_cancels_rounds and
        ::test_outside_cancel_stays_cancel_and_stops_heartbeat.
        """
        gate = self._identity_claim_gate
        if gate is None or not gate.enabled:
            return await self._run_rounds(sessions)
        self._claim_lost = None
        current = asyncio.current_task()
        # The caller may already carry cancel requests it caught without ``uncancel()``; only a
        # request made after this point is an outside cancel (PR #812 gate round 1 Obj 4, pinned
        # by tests/test_conductor_heartbeat_wiring.py::test_lost_in_previously_cancelled_caller).
        baseline = current.cancelling() if current is not None else 0
        task = asyncio.ensure_future(self._run_rounds(sessions))
        self._rounds_task = task
        try:
            return await task
        except asyncio.CancelledError:
            outside = current is not None and current.cancelling() > baseline
            if self._claim_lost is not None and not outside:
                raise IdentityClaimLost(self._claim_lost) from None
            raise
        finally:
            self._rounds_task = None

    def _on_heartbeat_done(self, request_id: str, task: asyncio.Future[HeartbeatOutcome]) -> None:
        """Done callback of a heartbeat loop: on ``LOST``, cancel the rounds (first loss wins)."""
        if task.cancelled() or task.exception() is not None:
            return
        if task.result() is not HeartbeatOutcome.LOST or self._claim_lost is not None:
            return
        rounds = self._rounds_task
        if rounds is None or rounds.done():
            return
        self._claim_lost = request_id
        logger.warning("identity_claim.heartbeat_lost_cancel thread=%s", self._thread_ref.thread_id)
        rounds.cancel()

    async def _stop_heartbeats_keeping_failure(self) -> None:
        """:meth:`_stop_heartbeats` on a path that is already failing: whatever the stop raises,
        a cancel included, is logged and not raised, so it never replaces the failure in flight
        (PR #812 gate round 2 advisory 2: one helper for the raised-rounds and board-end paths).
        Each supervisor failure is already logged as ``identity_claim.heartbeat_stop_failed``
        by :meth:`_stop_heartbeats`; this helper records only that it suppressed the raised
        failure, under its own event ``identity_claim.heartbeat_stop_suppressed`` at warning
        level, so log monitoring counts one error per failed supervisor (round 3 advisory 1;
        pinned by ...::test_failed_supervisor_does_not_skip_the_others). Pinned by
        tests/test_conductor_heartbeat_wiring.py::
        test_board_end_failure_still_stops_heartbeat and
        ::test_failed_supervisor_does_not_skip_the_others.
        """
        try:
            await self._stop_heartbeats()
        except BaseException as hb_exc:
            logger.warning(
                "identity_claim.heartbeat_stop_suppressed thread=%s (%s)",
                self._thread_ref.thread_id,
                type(hb_exc).__name__,
            )

    async def _stop_heartbeats(self) -> None:
        """Stop every heartbeat supervisor of this run and wait for each to finish (T48 C1).

        Runs after the board end and before the held-claim notice, so no local heartbeat is
        still running when the claim is reported or (from C2) released. A loop that had already
        ended on ``LOST`` is logged. Every supervisor is stopped even when an earlier one fails;
        the failures are logged and then raised, a cancel ahead of any other failure. Pinned by
        tests/test_conductor_heartbeat_wiring.py::test_run_end_stops_heartbeat_before_notice,
        ::test_raised_end_stops_heartbeat and ::test_failed_supervisor_does_not_skip_the_others.
        """
        supervisors, self._heartbeats = self._heartbeats, {}
        failures: list[BaseException] = []
        for request_id, supervisor in supervisors.items():
            try:
                outcome = await supervisor.stop()
            except BaseException as exc:
                logger.error(
                    "identity_claim.heartbeat_stop_failed thread=%s request_id=%s (%s)",
                    self._thread_ref.thread_id,
                    request_id,
                    type(exc).__name__,
                )
                failures.append(exc)
                continue
            if outcome is HeartbeatOutcome.LOST:
                logger.warning(
                    "identity_claim.heartbeat_lost thread=%s request_id=%s",
                    self._thread_ref.thread_id,
                    request_id,
                )
        for failure in failures:
            if isinstance(failure, asyncio.CancelledError):
                raise failure
        if failures:
            raise failures[0]

    def _record_held_claim_kinds(self) -> None:
        """Classify every held claim of this run once, from the board end's ``exit_confirmed``.

        A claim with no identity record, no board session or no exit read is passed
        ``exit_confirmed=None`` to :func:`held_notice_kind`. In the absence of a not-started proof
        that gives ``EXIT_UNCONFIRMED``; a claim carrying a not-started proof gets ``NOT_STARTED``
        (claims B and D of
        tests/test_conductor_held_claim_kinds.py::test_kinds_by_request_id_after_normal_end).
        Anything this raises is logged and swallowed, so on a raised run the run's own exception
        is the one re-raised (pinned by
        tests/test_conductor_held_claim_kinds.py::test_kind_failure_keeps_original_exception).
        """
        try:
            kinds: dict[str, NoticeKind] = {}
            for request_id, held in self._held_claims.items():
                identity = self._held_identities.get(request_id)
                confirmed = self._run_exits.get(identity) if identity is not None else None
                kinds[request_id] = held_notice_kind(
                    not_started=held.not_started, exit_confirmed=confirmed
                )
            self._held_claim_kinds = kinds
        except Exception as exc:
            logger.error(
                "identity_claim.kinds_failed thread=%s (%s)",
                self._thread_ref.thread_id,
                type(exc).__name__,
            )

    async def _notify_held_claims(self) -> None:
        """At the end of a run, post or log one notice for the claims it still holds.

        T48 A2b-2b (msg-14962, msg-14964): called at most once per run, from the normal end or,
        for a run whose rounds raised an ``Exception``, from the raised end; never from both, and
        not at all when the rounds were cancelled or the normal end's board end raised
        (tests/test_conductor_held_claim_notice_wiring.py::test_notice_called_once_per_run).
        Intended reader: the person who releases the claims; the post hands the thread to
        ``human`` in place of the role's last handoff. Fallback surface when the thread is gone or
        the post fails: the one ID-free operator log line of :func:`held_claims_log_line`
        (surface 1, the tick's own log).

        - No held claim: returns before anything, so nothing is read, posted or logged
          (tests/test_conductor_held_claim_notice_wiring.py::test_no_held_claim_reads_nothing).
        - Otherwise one ``chatroom_get_thread`` read; its newest message counts as the last post
          by the dispatched identity that this run observed after dispatch only when its id is
          :attr:`_last_role_post_id`. That is a post under the dispatched identity's ``author``,
          not proof of who sent it (msg-14959). :func:`plan_held_claims_notice` decides.
        - A read that fails gives LOG
          (::test_read_failure_logs_and_posts_nothing); a later post by the same author under a
          different id gives LOG (::test_later_post_same_author_logs_and_posts_nothing); a
          resolved thread gives the log line once (::test_resolved_thread_logs_once), and so
          does a post that raises (::test_post_failure_logs_once_and_keeps_outcome).
        - The read and the post are two separate calls with no conditional write: a post made
          between them is not detected, so the notice reflects the read's snapshot only.
        - Anything else this raises is logged and swallowed
          (::test_notice_failure_does_not_replace_outcome).
        """
        if not self._held_claims:
            return
        thread_id = self._thread_ref.thread_id
        try:
            latest_id: str | None = None
            latest_body: str | None = None
            try:
                messages, _count, _last = await self._read_thread_for_stop()
                if messages:
                    latest_id = _msg_id(messages[-1]) or None
                    latest_body = _content(messages[-1])
            except Exception as exc:
                logger.warning(
                    "identity_claim.notice_read_failed thread=%s (%s)",
                    thread_id,
                    type(exc).__name__,
                )
            recorded = self._last_role_post_id
            body = latest_body if recorded is not None and latest_id == recorded else None
            held = list(self._held_claims)
            plan = plan_held_claims_notice(
                held=held,
                kinds=self._held_claim_kinds,
                last_role_post_id=recorded,
                last_role_post=body,
                latest_msg_id=latest_id,
            )
            if plan.route is NoticeRoute.LOG:
                logger.warning("%s thread=%s", plan.text, thread_id)
                return
            log_line = held_claims_log_line([self._held_claim_kinds[r] for r in held])
            try:
                posted = await self._post_as_conductor_relay(plan.text)
            except Exception as exc:
                logger.warning(
                    "%s thread=%s post_failed=%s", log_line, thread_id, type(exc).__name__
                )
                return
            if not _msg_id(posted):
                logger.warning("%s thread=%s post_refused", log_line, thread_id)
        except Exception as exc:
            logger.error(
                "identity_claim.notice_failed thread=%s (%s)", thread_id, type(exc).__name__
            )

    async def _notify_claim_not_taken(self, refused: SpawnClaimRefused, latest: Any) -> None:
        """Post or log one notice when the identity claim answer is ``refused`` or ``unknown``.

        T48 A3 (msg-15467, msg-15470, msg-15472, and Einstein's go on msg-15472). Called from the
        two :meth:`_spawn` call sites, as soon as the claim result is known (a lost answer is
        ``unknown``), before the run stops on ``CLAIM_REFUSED``. Only an identity-claim refusal
        (``refused.identity_decision`` set) has a notice; a session-board refusal has none.

        Intended reader: the person who checks the claim in Magickit (``--list``). The post hands
        the thread to ``human`` in place of ``latest``'s handoff, so the next tick does not take
        the claim again (tests/test_conductor_claim_time_notice.py::
        test_posted_notice_stops_the_retry). Fallback surface when the thread is gone, the post
        fails, or ``latest`` is no longer the newest message: the ID-free operator log line of
        :func:`claim_time_log_line` (surface 1, the tick's own log). Duplicates are stopped by
        that newest-message check alone (msg-15470 Gap 2): no new de-duplication key. The read
        and the post are two separate calls, not one conditional write: a message that lands
        between them is not seen by the check (PR #795 gate advisory 5).

        - One ``chatroom_get_thread`` read; POST only when its newest message is ``latest`` and
          :func:`run_end_route` says POST
          (::test_stale_head_logs_and_posts_nothing).
        - A post that raises or is refused logs the line once. Whether the next tick takes the
          claim again follows the head it then observes, not the exception: if the post was
          never accepted, ``latest``'s handoff is still actionable and the claim is taken again
          (::test_post_failure_retries_next_tick); if the chatroom accepted the notice and only
          its answer was lost, the head already hands to ``human`` and no claim is taken
          (::test_post_accepted_then_answer_lost_does_not_retry).
        - Anything else this raises is logged and swallowed.
        """
        decision = refused.identity_decision
        if decision is None or decision.verdict not in ("refused", "unknown"):
            return
        verdict: ClaimTimeVerdict = "refused" if decision.verdict == "refused" else "unknown"
        thread_id = self._thread_ref.thread_id
        log_line = claim_time_log_line(verdict)
        try:
            latest_id = (_msg_id(latest) or None) if latest is not None else None
            newest_id: str | None = None
            try:
                messages, _count, _last = await self._read_thread_for_stop()
                if messages:
                    newest_id = _msg_id(messages[-1]) or None
            except Exception as exc:
                logger.warning(
                    "identity_claim.notice_read_failed thread=%s (%s)",
                    thread_id,
                    type(exc).__name__,
                )
            body = _content(latest) if latest is not None else None
            route = run_end_route(
                last_role_post=body,
                role_post_is_latest=latest_id is not None and newest_id == latest_id,
            )
            if route is NoticeRoute.LOG or body is None:
                logger.warning("%s thread=%s", log_line, thread_id)
                return
            request = decision.request
            text = render_claim_time_notice(
                verdict,
                project=request.project if request else self._thread_ref.project_id,
                identity=request.identity_key if request else "?",
                thread_id=request.thread_id if request else thread_id,
                executor=request.executor if request else self._identity_claim_executor,
                last_role_post=body,
                list_command=RECOVER_LIST_COMMAND,
                holder_thread_id=decision.holder_thread_id,
                holder_executor=decision.holder_executor,
                replayed=decision.replayed,
            )
            try:
                posted = await self._post_as_conductor_relay(text)
            except Exception as exc:
                logger.warning(
                    "%s thread=%s post_failed=%s", log_line, thread_id, type(exc).__name__
                )
                return
            if not _msg_id(posted):
                logger.warning("%s thread=%s post_refused", log_line, thread_id)
        except Exception as exc:
            logger.error(
                "identity_claim.notice_failed thread=%s (%s)", thread_id, type(exc).__name__
            )

    async def _end_board_sessions_after_raise(self, sessions: dict[str, SessionHandle]) -> None:
        """The end attempt of a run whose rounds raised (D-1).

        Re-raising is :meth:`run`'s job: it logs anything this raises and re-raises the run's own
        exception, and a task that cannot even be started reports every claim ``failed`` (pinned
        by tests/test_conductor_session_board_wiring.py::
        test_cleanup_task_start_failure_reports_and_reraises_original).

        The attempt runs as its own task and this coroutine only waits for it, at most
        :data:`BOARD_CLEANUP_TIMEOUT_S` (msg-13034 §1). That bounds how long :meth:`run` waits,
        even when the attempt swallows the cancel it is sent (pinned by
        tests/test_conductor_session_board_wiring.py::test_cleanup_swallowing_cancel_does_not_hold_run).
        It bounds nothing else (msg-13034 §1-5): after a timeout or an interrupt the task is
        asked to cancel but not awaited, so it can outlive the run; and ``asyncio.run`` (the
        daemon's entry point) cancels and waits for every task left at shutdown, so an attempt
        that keeps swallowing cancels holds up the process exit there.
        """
        task, claims, states = self._start_abort_cleanup(sessions)
        if task is None:
            # The attempt could not even be scheduled: every claim is still pending.
            self._record_pending_claims(claims, states, CLEANUP_REASON_FAILED)
            return
        await self._await_board_cleanup(task, claims, states)

    def _start_abort_cleanup(
        self, sessions: dict[str, SessionHandle]
    ) -> tuple[asyncio.Task[None] | None, dict[str, SessionClaim], dict[str, _CleanupClaimState]]:
        """Start the end attempt task of a raised run; every claim starts ``PENDING``.

        The task works on a snapshot of the claims (and of the refused set): it never touches
        the live ``_board_claims``, which only the waiter drops (:meth:`_record_pending_claims`),
        so an attempt that ends late cannot remove a later claim (PR #727 gate round 1,
        objection 3). If the task cannot be created (a task factory that raises, …) the
        coroutine is closed unstarted, the failure logged, and ``None`` returned in place of the
        task; the caller then reports every claim ``failed`` (pinned by
        tests/test_conductor_session_board_wiring.py::test_cleanup_task_start_failure_reports_and_reraises_original).
        """
        claims = dict(self._board_claims)
        refused = frozenset(self._board_refused)
        states = dict.fromkeys(claims, _CleanupClaimState.PENDING)
        snapshot = _CleanupSnapshot(
            claims=claims, refused=refused, states=states, exits=self._run_exits
        )
        coro = self._end_board_sessions(sessions, snapshot=snapshot)
        try:
            task = asyncio.create_task(coro)
        except BaseException as exc:
            coro.close()
            logger.warning(
                "session_board.cleanup_start_failed thread=%s (%s)",
                self._thread_ref.thread_id,
                type(exc).__name__,
            )
            return None, claims, states
        self._abort_cleanup_tasks.add(task)
        task.add_done_callback(self._abort_cleanup_done)
        return task, claims, states

    async def _await_board_cleanup(
        self,
        task: asyncio.Task[None],
        claims: dict[str, SessionClaim],
        states: dict[str, _CleanupClaimState],
    ) -> None:
        """Wait for the end attempt ``task`` and record its ``PENDING`` claims. Never raises.

        The one place ``cleanup_incomplete`` is written for a raised run (msg-13036 §1): once per
        claim still ``PENDING`` after the wait, whatever ended it, with a reason from how it
        ended (msg-13038 §1). An interrupt of the wait itself (a second cancel, …) is logged by
        type and not re-raised: the caller re-raises the run's own exception (msg-13038 §2).
        Pinned by tests/test_conductor_session_board_wiring.py::
        test_cleanup_swallowing_cancel_does_not_hold_run (``timeout``),
        ::test_cancel_while_waiting_reraises_original_runtime_error (``interrupted``),
        ::test_cleanup_task_raising_records_failed and
        ::test_claim_outcomes_split_within_one_attempt (``failed``) and
        ::test_cleanup_cancelled_before_start_records_cancelled (``cancelled``).
        """
        thread_id = self._thread_ref.thread_id
        try:
            done, _not_done = await asyncio.wait({task}, timeout=BOARD_CLEANUP_TIMEOUT_S)
        except BaseException as interrupt:
            logger.warning(
                "session_board.cleanup_interrupted thread=%s (%s)",
                thread_id,
                type(interrupt).__name__,
            )
            self._record_pending_claims(claims, states, CLEANUP_REASON_INTERRUPTED)
            task.cancel()
            return
        if not done:
            logger.warning(
                "session_board.cleanup_timeout thread=%s after %ss",
                thread_id,
                BOARD_CLEANUP_TIMEOUT_S,
            )
            self._record_pending_claims(claims, states, CLEANUP_REASON_TIMEOUT)
            task.cancel()
            return
        # Ended in time. Cancelled (before its first step included): ``cancelled``. Raised, or
        # returned with a claim whose own handling raised: ``failed``.
        reason = CLEANUP_REASON_CANCELLED if task.cancelled() else CLEANUP_REASON_FAILED
        self._record_pending_claims(claims, states, reason)

    def _record_pending_claims(
        self,
        claims: dict[str, SessionClaim],
        states: dict[str, _CleanupClaimState],
        reason: str,
    ) -> None:
        """Report each ``PENDING`` claim once as ``cleanup_incomplete``; drop every claim."""
        board = self._session_board
        self._board_claims = {}
        self._board_refused.clear()
        if board is None:
            return
        for identity, claim in claims.items():
            if states.get(identity) is _CleanupClaimState.PENDING:
                board.report_row_open(claim, ROW_OPEN_CLEANUP_INCOMPLETE, reason=reason)

    def _abort_cleanup_done(self, task: asyncio.Task[None]) -> None:
        """Done callback of an end attempt task: release it and collect its outcome.

        A cancelled task is only logged (its ``exception()`` would raise ``CancelledError``);
        otherwise the exception is retrieved, so asyncio does not warn that it never was. Pinned
        by tests/test_conductor_session_board_wiring.py::test_late_cleanup_exception_is_collected.
        """
        self._abort_cleanup_tasks.discard(task)
        thread_id = self._thread_ref.thread_id
        if task.cancelled():
            logger.info("session_board.cleanup_task_cancelled thread=%s", thread_id)
            return
        exc = task.exception()
        if exc is not None:
            logger.warning(
                "session_board.cleanup_task_raised thread=%s (%s)", thread_id, type(exc).__name__
            )

    def _report_unresolved_claims(self) -> None:
        """Report every claim :meth:`_end_board_sessions` did not settle, and drop it."""
        board = self._session_board
        claims, self._board_claims = self._board_claims, {}
        self._board_refused.clear()
        if board is None:
            return
        for claim in claims.values():
            board.report_row_open(claim, ROW_OPEN_CLEANUP_INCOMPLETE)

    async def _run_rounds(self, sessions: dict[str, SessionHandle]) -> ConductorOutcome:
        """The rounds of :meth:`run`; ``sessions`` is filled with the identities spawned here.

        Each turn re-reads the thread (the prior turn's reply was posted synchronously by
        ``dispatch`` → gateway). **Precondition**: the gateway is read-your-writes consistent for a
        single thread (magickit/conclair is; the shipped ``ChatroomWatcher`` relies on the same), so
        the next read reflects the just-posted reply. Under a merely eventually-consistent transport
        the no-progress guard could stop a round early — fail-safe (it routes to a human, no
        corruption); a confirm-poll for that case is a PR-2 follow-up (Tier B msg-530).
        One adapter session is kept per participant **identity** and reused across turns (so a
        participant accumulates context in its session); each identity is (re-)spawned lazily.
        """
        # ``sessions`` is keyed by identity, not role: two distinct personas sharing a role must
        # each get their own session, else the second persona's turn is misrouted to the first
        # (Tier B msg-526).
        processed_msg_id: str | None = None
        forced = 0
        forced_saveable = 0
        for round_index in range(self._max_rounds):
            if self._run_phase is not None:
                self._run_phase.rounds_started = round_index + 1
            self._begin_round()
            # Control first: a `hold` then costs one MCP read and no thread fetch, and reading it
            # per round rather than per run is what bounds an operator's HOLD to one round of
            # latency. Unreadable ⇒ `hold` (control.FAILSAFE_CONTROL_STATE) — never fail open.
            if await self._read_control() is ControlState.HOLD:
                return self._stop(
                    round_index, StopReason.HOLD, processed_msg_id, forced, forced_saveable
                )
            # Summon (v1.6 §4): read off the same control response(s), after HOLD (HOLD → quarantine
            # → Summon). A round boundary is after the previous round's handoff was posted.
            if self._summon_yield_to is not None:
                logger.info(
                    "conductor.summon_yield thread=%s yield_to=%s round=%d",
                    self._thread_ref.thread_id,
                    self._summon_yield_to,
                    round_index,
                )
                return self._stop(
                    round_index,
                    StopReason.SUMMON_YIELD,
                    processed_msg_id,
                    forced,
                    forced_saveable,
                    yield_to=self._summon_yield_to,
                )
            messages = await self._fetch_messages()
            if not messages:
                return self._stop(
                    round_index, StopReason.EMPTY, processed_msg_id, forced, forced_saveable
                )
            latest = messages[-1]
            latest_msg_id = _msg_id(latest)
            self._note_role_post(messages)
            if self._stop_ledger is not None:
                self._stop_origin = (latest_msg_id, _content(latest))
            # No-progress guard: the role dispatched last round posted nothing new (empty reply /
            # self-filtered / handed to itself). Do not spin — flag a human (Obj3 spirit).
            if processed_msg_id is not None and latest_msg_id == processed_msg_id:
                return await self._new_notice_stop(
                    round_index,
                    StopReason.NO_PROGRESS,
                    latest,
                    forced,
                    forced_saveable,
                    why="起動した role が新しい投稿をしなかった (dispatched_silent)",
                )
            # §2.6 decision log (U4a): record the ``DECIDED:`` / ``DEFERRED:`` lines of every
            # message in the thread, not only the head — a decision message can be buried under a
            # later message before any tick reads it (PR #418 gate, finding 1). Observation only —
            # never changes the routing below.
            self._record_decision_lines(messages)

            # One shared head resolution (T-conductor-passes-thread-to-session-tools, Obj-3-3):
            # ``mindwire turn-eligible`` calls the same function, so the manual lane cannot
            # disagree with this routing. It forwards both inputs beyond the body:
            # Layer 3 (Bohr msg-179 §3): the structured envelope field wins over the body's
            # ``NEXT:`` line, and the body is used only as a lint against it (§3-2 — same
            # resolver, no second parser). msg-1438's silent 2-day stall was exactly the case
            # a judgement-page decide carried this field but no ``NEXT:`` line; without this
            # read the conductor stopped on NO_HANDOFF. Absent field ⇒ backward-compatible
            # body-only routing (rows 1-2 of §3-1's truth table).
            # Boundary 5: a legacy ``NEXT: none`` posted after the cutoff is MALFORMED (and,
            # once its cutoff is set, a ``NEXT: operator``) -- decided by the posting time.
            handoff = resolve_head_handoff(latest, self._roster)
            # D2 (msg-8871 / msg-8874): ``NEXT: Fermi`` only on a thread Fermi owns. Applied to
            # the handoff every branch below reads, so the refusal reaches ``_route`` as a
            # malformed head -- stopped, with its notice, ahead of the spawnability check that
            # would otherwise park it as an ordinary spawn-blocked stop.
            # Both raw sides go in with the reconciled handoff: a Fermi named on either side is
            # refused even when reconciliation made the target something else (PR #562 gate,
            # finding 1).
            handoff = scope_fermi_handoff(
                handoff,
                thread_owner=self._thread_owner,
                body=_content(latest),
                next_participant=_next_participant(latest),
            )
            # Row 5 of §3-1: the field and the body disagree. The Handoff has been rewritten to
            # HUMAN (safety valve) and carries the divergence so we can log it as observability
            # BEFORE the routing decision below acts on the escalated kind. Recording is loud and
            # non-blocking — the turn still terminates at the human this round, exactly what the
            # truth table requires.
            #
            # T-reconcile-field-mismatch-flag-overloaded: the reason is split into two codes so
            # this log line is self-describing on its own (a human reader tells "the writer named
            # two different targets" apart from "the writer put garbage in the field" without
            # re-deriving it from the raw tokens, and a programmatic consumer counts them apart
            # without duplicating :mod:`.handoff`'s resolver). Same escalation, different cause.
            if handoff.via_role_alias:
                # D3 (T-next-role-name-stands-down-to-human): a role name resolved to the one
                # roster identity holding it. Logged so the frequency of role-name handoffs stays
                # measurable after they stopped standing down.
                logger.info(
                    "conductor.handoff.role_alias msg=%s token=%r identity=%s role=%s",
                    latest_msg_id,
                    handoff.token,
                    handoff.identity,
                    handoff.role.value if handoff.role is not None else None,
                )
            if handoff.mismatch_reason is not None:
                logger.warning(
                    "conductor next_participant field/body mismatch: msg=%s reason=%s "
                    "field=%r body_target=%r → escalating to human",
                    latest_msg_id,
                    handoff.mismatch_reason.value,
                    handoff.token,
                    handoff.mismatch_body_token,
                )

            # PR-gate (PR-2b-2): ``NEXT: pr-review <ref>`` fires the Tier B independent naysayer
            # review synchronously (ADR-19 N-1) and routes by the *verdict* — not by any parsed NEXT
            # line — so the gate trusts the deterministic driver outcome, not an author (msg-557).
            # APPROVE / COMMENT → stop at the human (Tier-C merge; the daemon never merges, D-5).
            # REQUEST_CHANGES → dispatch the implementer to fix (carve-out ②: verdict-driven, so
            # guard (i) is never consulted). No orchestrator / no implementer persona → human.
            if handoff.kind is HandoffKind.PR_REVIEW:
                # Validate AND normalize the ref once here: parse it to the canonical owner/repo#n
                # slug so the gate always fires on a canonical ref (a raw URL is normalized here),
                # and an unparseable ref fails safe to the human instead of reaching fire_pr_review
                # (Tier B PR #103 round 4/5).
                parsed_ref = parse_pr_ref(handoff.token) if handoff.token else None
                if self._orchestrator is None or parsed_ref is None:
                    return await self._pr_gate_stop(
                        round_index,
                        StopReason.HUMAN,
                        latest_msg_id,
                        forced,
                        forced_saveable,
                        detail="pr_gate_unrouted",
                        pr_token=handoff.token,
                        why=(
                            "orchestrator が無い"
                            if self._orchestrator is None
                            else "PR ref を解釈できない"
                        )
                        + "ため PR-gate を起動できませんでした。gate は走っておらず、"
                        "この PR のレビューはまだ始まっていません",
                    )
                # Settled PR (msg-7560 v0.4 (b)). Before admission, and so before R0-OVERRIDE: a
                # merged / closed PR is never re-gated (§F.1.1), whoever wrote the nomination.
                # The post is authored by ``pr-event-relay`` and ends in none / the proposer /
                # operator — never ``pr-review`` — so the next tick does not come back here, and
                # 1b (which reads only ``pr-gate-relay`` tails) does not post it a second time.
                settled_msg = await self._post_if_pr_settled(parsed_ref)
                if settled_msg is not None:
                    return self._stop(
                        round_index,
                        StopReason.PR_SETTLED,
                        _msg_id(settled_msg) or latest_msg_id,
                        forced,
                        forced_saveable,
                    )
                # Pre-gate CI-wait admission (design v0.3.1 §5.2A). Decided BEFORE the gate is
                # fired, from machine facts only (the head's rollup + two clocks + two head sets
                # read back off this thread) — the third edge of §5.2A.6, which is neither guard
                # (i) nor carve-out ②. ``None`` (no source wired, or the rollup could not be
                # read) falls through to the pre-wiring path below unchanged.
                admitted = await self._admit(parsed_ref, latest, messages)
                if admitted is not None:
                    decision, rollup, unknown_since = admitted
                    if decision.admission is GateAdmission.DEFER:
                        # R1a / R2 / R1e. Post nothing, summon nobody: the next tick re-derives
                        # this from a fresh rollup. This is where §5.2A.7's "pending gate
                        # invocations 3 → 0" and "relay COMMENT noise 3 → 0" are actually paid.
                        # The one exception is the FIRST R1e on a (head, base): it records when
                        # the UNKNOWN started, which is the R1e / R1f clock (v0.5').
                        if decision.rule == "R1e" and unknown_since is None:
                            wait_msg = await self._post_mergeable_unknown(parsed_ref.slug, rollup)
                            return self._stop(
                                round_index,
                                StopReason.CI_WAIT,
                                _msg_id(wait_msg) or latest_msg_id,
                                forced,
                                forced_saveable,
                            )
                        return self._stop(
                            round_index, StopReason.CI_WAIT, latest_msg_id, forced, forced_saveable
                        )
                    if decision.admission is GateAdmission.ALREADY_REVIEWED:
                        # R6. A verdict for this exact head is already in the thread; re-firing
                        # would buy a second opinion on an unchanged diff. Stop at the human, the
                        # same terminal the first verdict's own APPROVE / COMMENT reached — the
                        # earlier verdict's ``NEXT:`` is authoritative and is NOT re-parsed here
                        # (no author is trusted, msg-557).
                        # The note (msg-7556 (b) / msg-7560 v0.4 (c)) moves the head off the
                        # ``pr-review`` nomination: without it every tick re-ran this same R6 and
                        # stopped in silence (magickit#111, 91 spins). Its admission heading is
                        # what 1b reads, so a later merge of this PR still reaches the thread.
                        # Advisory promotion (T-gate-advisory-approve-pr-review-rejected-by-r6
                        # v0.2): when this head's verdict was an advisory APPROVE sent to the
                        # implementer for triage and that implementer handed it back, the note
                        # carries the APPROVE on to MERGE (dispatch the implementer, below) or
                        # to the merge wait, without re-firing the gate.
                        note, note_route = await self._post_already_reviewed_note(
                            parsed_ref.slug, decision, rollup, messages, latest
                        )
                        note_id = _msg_id(note)
                        implementer_identity = self._implementer_identity
                        if note_route is not _R6Route.MERGE:
                            note_reason = self._gate_stop_reason(
                                StopReason.MERGE_WAIT
                                if note_route is _R6Route.MERGE_WAIT
                                else StopReason.HUMAN
                            )
                            return await self._pr_gate_stop(
                                round_index,
                                note_reason,
                                note_id or latest_msg_id,
                                forced,
                                forced_saveable,
                                detail="pr_gate_escalated" if note_id else "pr_gate_unrouted",
                                pr_token=parsed_ref.slug,
                                why="既にレビュー済みであることの注記を投稿できませんでした",
                            )
                        # MERGE: the same two fail-safes and the same dispatch as the verdict
                        # relay's MERGE route below.
                        if not note_id or not implementer_identity:
                            failsafe_reason = self._gate_stop_reason(StopReason.HUMAN)
                            return await self._pr_gate_stop(
                                round_index,
                                failsafe_reason,
                                note_id or latest_msg_id,
                                forced,
                                forced_saveable,
                                detail="pr_gate_unrouted",
                                pr_token=parsed_ref.slug,
                                why=(
                                    "既にレビュー済みの注記の msg_id を取得できず、"
                                    "投稿を確認できなかった"
                                    if not note_id
                                    else "implementer が居ない"
                                )
                                + "ため、merge を implementer に渡せませんでした",
                            )
                        if self._slices_before_implementer(note):
                            return self._stop(
                                round_index, StopReason.SLICE_END, note_id, forced, forced_saveable
                            )
                        gave_up = await self._dispatch_implementer(
                            sessions,
                            implementer_identity,
                            note,
                            with_appended_trigger(messages, note),
                            round_index=round_index,
                            forced=forced,
                            forced_saveable=forced_saveable,
                        )
                        if gave_up is not None:
                            return gave_up
                        processed_msg_id = note_id
                        continue
                    if decision.admission is GateAdmission.ROUTE_HUMAN:
                        # R3 (CI stuck past the cap) / R5 (red twice on one head, no new push) /
                        # R1d (sent back once already, still conflicting on the same head) /
                        # R1f (GitHub left mergeable UNKNOWN past CAP_MERGE_UNKNOWN).
                        # The escalation is POSTED, not merely returned: a human summoned without
                        # the reason in the thread is a stop nobody can act on, and ``reason``
                        # already names the stuck checks and which clock decided.
                        escalation = await self._post_admission_escalation(
                            parsed_ref.slug, decision
                        )
                        escalation_reason = self._gate_stop_reason(StopReason.HUMAN)
                        return await self._pr_gate_stop(
                            round_index,
                            escalation_reason,
                            _msg_id(escalation) or latest_msg_id,
                            forced,
                            forced_saveable,
                            detail=(
                                "pr_gate_escalated" if _msg_id(escalation) else "pr_gate_unrouted"
                            ),
                            pr_token=parsed_ref.slug,
                            why=(
                                "PR-gate が人に渡すと判断しましたが、"
                                "その理由の投稿結果の msg_id を取得できず、"
                                "投稿を確認できませんでした: "
                                f"{decision.reason}"
                            ),
                        )
                    if decision.admission is GateAdmission.ROUTE_IMPLEMENTER:
                        # R4: first red on this head (E-CI-RED — the CI-fix edge, NOT carve-out
                        # ②; no verdict exists to relay). R1c: first conflict on this head — the
                        # same edge and the same single path; only the post's instruction and
                        # its marker's ``cause`` differ. The ci-route marker on this post is what
                        # lets the NEXT tick's R5 / R1d tell a second time apart from this one.
                        route_msg = await self._post_ci_route(parsed_ref.slug, decision, rollup)
                        route_msg_id = _msg_id(route_msg)
                        implementer_identity = self._implementer_identity
                        if not route_msg_id or not implementer_identity:
                            # Same two fail-safes as the REQUEST_CHANGES path: without a msg_id
                            # the no-progress guard cannot track the continue path, and without
                            # exactly one implementer persona there is nobody to dispatch.
                            route_reason = self._gate_stop_reason(StopReason.HUMAN)
                            return await self._pr_gate_stop(
                                round_index,
                                route_reason,
                                route_msg_id or latest_msg_id,
                                forced,
                                forced_saveable,
                                detail="pr_gate_unrouted",
                                pr_token=parsed_ref.slug,
                                why=(
                                    "CI の差し戻しの msg_id を取得できず、投稿を確認できなかった"
                                    if not route_msg_id
                                    else "implementer が居ない"
                                )
                                + "ため、CI の修正を implementer に渡せませんでした",
                            )
                        # Gate-only slice (msg-6313 §1'): the ci-route post is written (its marker
                        # keys the next R5) and stays the head; the implementer is resumed from it
                        # on a later tick, in the role lane.
                        if self._slices_before_implementer(route_msg):
                            return self._stop(
                                round_index,
                                StopReason.SLICE_END,
                                route_msg_id,
                                forced,
                                forced_saveable,
                            )
                        # R-1b (T-dispatched-turn msg-4871 §3): ``route_msg`` was posted after
                        # this round's fetch, so it is not in ``messages``. The context builder
                        # requires the trigger to be present; append it NON-destructively so
                        # nothing else this round reads sees a changed list.
                        gave_up = await self._dispatch_implementer(
                            sessions,
                            implementer_identity,
                            route_msg,
                            with_appended_trigger(messages, route_msg),
                            round_index=round_index,
                            forced=forced,
                            forced_saveable=forced_saveable,
                        )
                        if gave_up is not None:
                            return gave_up
                        processed_msg_id = route_msg_id
                        continue
                    # GateAdmission.INVOKE (R0-OVERRIDE / R1b / R7) falls through. R1b / R7
                    # reach here only when mergeable is known (R1e / R1f replace them otherwise).
                # D1' (msg-9835): the gate posts a GitHub review, so it is not started without
                # its reserve. Nothing has been posted on this path yet (INVOKE posts nothing).
                self._check_budget(
                    "pr_gate",
                    rounds=round_index,
                    last_msg_id=latest_msg_id,
                    forced=forced,
                    forced_saveable=forced_saveable,
                )
                relay_route, relay_msg = await self._fire_pr_gate(parsed_ref.slug)
                relay_msg_id = _msg_id(relay_msg)
                self._note_round_post(relay_msg_id)
                implementer_identity = self._implementer_identity
                # U3' (T-tier-c-admission-gate msg-4776): WHERE to go is decided once, by the relay
                # writer (``gate_records.decide_relay_route``), and read here off the relay — this
                # branch no longer re-derives it from the verdict. What stays here are the two
                # execution fail-safes, which are not policy: a missing relay id (post result with
                # no msg_id) breaks no-progress tracking on the continue path (Tier B msg-572 #2),
                # and no implementer persona means nobody to dispatch. Both stop at the human.
                # Both IMPLEMENTER (fix / triage) and MERGE (an auto-merge-base APPROVE the
                # implementer merges itself, T-gate-relay-routes-develop-approvals-to-human D4)
                # dispatch the implementer on the relay.
                if (
                    not relay_msg_id
                    or relay_route not in _IMPLEMENTER_DISPATCH_ROUTES
                    or not implementer_identity
                ):
                    last = relay_msg_id or latest_msg_id
                    reason = (
                        StopReason.MERGE_WAIT
                        if relay_msg_id and is_merge_wait_relay(_content(relay_msg))
                        else StopReason.HUMAN
                    )
                    # A receiving thread's relay ends in ``STOP: done`` (orchestrator), but only
                    # once it was posted: a relay that failed to post still stops at the human.
                    if relay_msg_id:
                        reason = self._gate_stop_reason(reason)
                    # The relay explains the stop only when it was posted and routes to nobody
                    # the conductor dispatches; any other fail-safe here is unrouted (msg-13200).
                    relay_explains = (
                        bool(relay_msg_id) and relay_route not in _IMPLEMENTER_DISPATCH_ROUTES
                    )
                    return await self._pr_gate_stop(
                        round_index,
                        reason,
                        last,
                        forced,
                        forced_saveable,
                        detail="pr_gate_escalated" if relay_explains else "pr_gate_unrouted",
                        pr_token=parsed_ref.slug,
                        why=(
                            "PR-gate の結果の msg_id を取得できず、投稿を確認できなかった"
                            if not relay_msg_id
                            else "implementer が居ない"
                            if not implementer_identity
                            else "PR-gate の結果の route を dispatch できない"
                        )
                        + "ため、PR-gate の後を誰にも渡せませんでした",
                    )
                # Gate-only slice (msg-6313 §1'): the relay is posted and stays the head; the
                # implementer is resumed from it on a later tick, in the role lane. An advisory
                # APPROVE that routes to the implementer (U3') is not resumable and is not sliced.
                if self._slices_before_implementer(relay_msg):
                    return self._stop(
                        round_index, StopReason.SLICE_END, relay_msg_id, forced, forced_saveable
                    )
                # Dispatch the implementer on the RELAY event (the verdict + critique), not its own
                # pr-review trigger — else it wakes blind to what it must fix (Tier B msg-567 #1).
                # R-1b: ``relay_msg`` post-dates this round's fetch; hand the builder
                # ``[*messages, relay_msg]`` (a new list — ``messages`` stays as fetched).
                gave_up = await self._dispatch_implementer(
                    sessions,
                    implementer_identity,
                    relay_msg,
                    with_appended_trigger(messages, relay_msg),
                    round_index=round_index,
                    forced=forced,
                    forced_saveable=forced_saveable,
                )
                if gave_up is not None:
                    return gave_up
                # Track the relay: a silent implementer leaves the relay as the next latest, so the
                # no-progress guard stops it (the relay's NEXT is never re-routed).
                processed_msg_id = relay_msg_id
                continue

            # Gate resume (:mod:`.gate_resume`, Bohr msg-6316 / msg-6318). A PR-gate post at the
            # head (an RC relay or an R4 ci-route) that no run has acted on yet. Only a VERIFIED
            # check — GitHub's state read back now, never the author name — dispatches the
            # implementer; UNAVAILABLE / STALE stop silently for the next tick; CONTRADICTED falls
            # through to ``_route`` below, i.e. exactly the path this head took before.
            candidate = resume_candidate(
                author=_author(latest),
                body=_content(latest),
                names_implementer=(
                    handoff.kind is HandoffKind.ROLE and handoff.role is self._implementer_role
                ),
            )
            resume_identity = self._implementer_identity
            if candidate is not None and resume_identity:
                # Verify once, then the watchdog, whatever the outcome (Bohr msg-7565, endorsed by
                # Einstein): UNAVAILABLE / STALE post nothing, and a VERIFIED dispatch of an
                # implementer that posts nothing leaves the same head too — ``launches_same_head``
                # counts the head, not the role — so this one check is the bound on all of them.
                # The check's outcome rides into the STALLED notice as its ``cause``.
                check = await verify_resume(
                    candidate,
                    rollup_source=self._rollup_source,
                    review_source=self._review_source,
                    review_login=self._review_login,
                    head_source=self._head_source,
                    merge_source=self._merge_source,
                    history=_history_before(messages, latest),
                    implementer=resume_identity,
                )
                log_resume_check(candidate, check)
                stalled = await self._stand_down_if_stalled(
                    round_index,
                    latest_msg_id,
                    resume_identity,
                    forced,
                    forced_saveable,
                    cause=_resume_cause(check),
                )
                if stalled is not None:
                    return stalled
                if check.outcome is ResumeOutcome.VERIFIED:
                    # msg-15132 Obj-1-1: the post is unauthenticated, so the implementer is
                    # handed an instruction rebuilt from what the check read on GitHub; the
                    # ``msg_id`` is kept, so processed-head tracking and the watchdog are as
                    # before. Kinds not rebuilt yet keep the post (see resume_trigger_body).
                    rebuilt = resume_trigger_body(candidate, check, resume_identity)
                    trigger = latest if rebuilt is None else {**latest, "content": rebuilt}
                    gave_up = await self._dispatch_implementer(
                        sessions,
                        resume_identity,
                        trigger,
                        messages,
                        round_index=round_index,
                        forced=forced,
                        forced_saveable=forced_saveable,
                    )
                    if gave_up is not None:
                        return gave_up
                    processed_msg_id = latest_msg_id
                    continue
                if check.outcome in (ResumeOutcome.UNAVAILABLE, ResumeOutcome.STALE):
                    return self._stop(
                        round_index, StopReason.RESUME_RETRY, latest_msg_id, forced, forced_saveable
                    )
                if check.outcome is ResumeOutcome.ALREADY_MERGED:
                    # msg-11392 Obj-1-3: the implementer this relay woke merged the reviewed head
                    # and its run ended before it reported. Nobody is started; the fact is posted
                    # and its ``NEXT:`` (the proposer) is the new head.
                    merged_msg = await self._post_already_merged(candidate, check)
                    return self._stop(
                        round_index,
                        StopReason.PR_SETTLED,
                        _msg_id(merged_msg) or latest_msg_id,
                        forced,
                        forced_saveable,
                    )
                # CONTRADICTED: fall through to the ordinary route.

            # D-4' G3: fetch the Decider's veto answer for a naysayer proceed BEFORE the synchronous
            # ``_route`` consults it. Only called when every other carve-out ③ condition already
            # holds (``carve_out_iii_admissible``, the same rule ``_route`` applies), so a
            # proposer's handoff, a supervised project or an undeclared proceed costs no call.
            await self._prefetch_proceed_veto(handoff, messages, round_index)
            route = self._route(handoff, messages)
            await self._push_ownership(messages)
            continuation, self._continuation = self._continuation, None
            if continuation is not None:
                acted = await self._act_on_continuation(
                    continuation,
                    sessions,
                    messages,
                    latest_msg_id,
                    round_index=round_index,
                    forced=forced,
                    forced_saveable=forced_saveable,
                )
                if acted is not None:
                    return acted
                processed_msg_id = latest_msg_id
                continue
            target_role = route.target_role
            target_identity = route.target_identity
            is_forced = route.is_forced
            is_saveable = route.is_saveable
            spawn_blocked = route.spawn_blocked
            stop_reason = route.stop_reason
            # Tier-C Decider hook: right after the rule-based routing decision, before it is acted
            # on. Observation only — the hook reads ``_route``'s outputs, never writes them back.
            decider_result = await self._decider_hook(
                handoff,
                messages,
                round_index,
                stop_reason,
                is_forced=is_forced,
                target_role=target_role,
                spawn_blocked=spawn_blocked,
            )
            # Tier-C admission gate, enforced (DECIDED 2e-1b). Only a turn ``_route`` stopped at the
            # human is a candidate: a forced naysayer consult has not reached the human yet, and a
            # spawn-blocked dead end is not somebody asking. A bounce posts the notice and
            # dispatches the author directly on it (as the PR-gate relay dispatches the
            # implementer) — routing the notice's ``NEXT: <author>`` through ``_route`` would send
            # an implementer author into guard (i).
            if (
                target_role is None
                and stop_reason is StopReason.HUMAN
                and not spawn_blocked
                and self._tierc_gate is not None
            ):
                bounce_msg = await self._enforce_tierc_gate(
                    handoff, latest, decider_result, messages
                )
                if bounce_msg is not None:
                    author_identity, author_role = self._roster_entry(_author(latest))
                    handle = sessions.get(author_identity)
                    if handle is None:
                        spawned = await self._spawn(author_role, author_identity)
                        if isinstance(spawned, SpawnClaimRefused):
                            # Anchored on the bounce: it is the newest message and the
                            # handoff the author was to act on (tests/
                            # test_conductor_claim_time_notice.py::
                            # test_author_role_refusal_notice_anchors_on_the_bounce).
                            await self._notify_claim_not_taken(spawned, bounce_msg)
                            return self._claim_refused_stop(
                                round_index,
                                spawned,
                                latest_msg_id,
                                forced,
                                forced_saveable,
                            )
                        if isinstance(spawned, SpawnGaveUp):
                            return self._stop(
                                round_index,
                                StopReason.HUMAN,
                                spawned.notice_msg_id,
                                forced,
                                forced_saveable,
                                detail="spawn_gave_up",
                            )
                        handle = spawned
                        sessions[author_identity] = handle
                    parked = await self._dispatch_recording(
                        handle,
                        bounce_msg,
                        with_appended_trigger(messages, bounce_msg),
                        role=author_role,
                        rounds=round_index,
                        forced=forced,
                        forced_saveable=forced_saveable,
                        identity=author_identity,
                    )
                    if parked is not None:
                        return self._stop(
                            round_index,
                            StopReason.HUMAN,
                            parked,
                            forced,
                            forced_saveable,
                            detail="dispatch_parked",
                        )
                    # A silent author leaves the notice as the next latest → NO_PROGRESS.
                    processed_msg_id = _msg_id(bounce_msg)
                    continue
            # DECIDED 2e-2: the head reaches the human (not bounced above) → the digest's Jev line.
            if target_role is None and stop_reason is StopReason.HUMAN and not spawn_blocked:
                self._annotate_tierc(handoff, latest, decider_result)
            if target_role is None:
                assert stop_reason is not None  # _route always sets a reason when it stops
                # Bohr msg-179 §6 invariant: a message that carries a non-null next_participant
                # field cannot stop the conductor on NO_HANDOFF. The Layer-3 resolver rewrites
                # every field-bearing case into ROLE / HUMAN / NONE / PR_REVIEW (target
                # divergence and unresolvable-field both go to HUMAN with a set
                # ``mismatch_reason``), so a NO_HANDOFF here implies the field was None / empty —
                # the pre-Layer-3 path. This branch is structurally unreachable when the field is
                # set; the assertion pins it that way so a future refactor of the resolver cannot
                # silently re-open msg-1438's 2-day silent stall (§3-1 row 3).
                # The one exception is a refused ``NEXT: operator`` (``operator_fault``): it is a
                # NO_HANDOFF that always posts its stand-down notice, so it cannot be msg-1438's
                # silent stall even when a field is present (PR #402 gate, 82ec032).
                assert not (
                    stop_reason is StopReason.NO_HANDOFF
                    and _next_participant(latest) is not None
                    and handoff.operator_fault is None
                ), (
                    f"§6 invariant broken: NO_HANDOFF on msg with next_participant set "
                    f"(msg={latest_msg_id!r}, field={_next_participant(latest)!r})"
                )
                # Leave the reason in the thread for the stops whose cause is not readable from
                # the head itself (§6.1 / §6.4). The posted id becomes ``last_msg_id`` — the same
                # treatment the R3/R5 admission escalation gets — so the sweep records the stop
                # against the message a human will actually open.
                notice = self._terminal_notice(handoff, _author(latest), stop_reason)
                guard_i_redirected = False
                redirect_msg_id = ""
                head_msg_id = _msg_id(latest)
                # T44 (Bohr msg-4569 異議 1): an identity that did not resolve is a stand-down, and
                # the thread HAS resolved, so the report goes to this thread — never elsewhere. The
                # decision is the one ``_route`` already made (``spawn_blocked`` / NO_HANDOFF on a
                # named-but-unknown target); this only names it on the event log.
                stand_down = self._identity_stand_down(handoff, stop_reason, spawn_blocked)
                if stand_down is not None:
                    emit_stand_down(stand_down)
                    if notice is not None:
                        # D7: the board tells a routing stand-down from a decision by this marker
                        # (``parked_lane``), not by the prose. Same placement as the other stop
                        # notices: above the final ``NEXT: human``, one blank line between.
                        notice = _with_stop_marker(notice, stand_down)
                if notice is not None:
                    posted = await self._post_as_relay(notice)
                    if stand_down is not None and not _msg_id(posted):
                        # "chatroom で言えたら exit 0、言えなかったら非 0" (msg-4569): the notice
                        # did not land (resolved thread / no msg_id), so this stop is silent in the
                        # chatroom and must exit non-zero → wrapper quarantine + Discord.
                        raise StandDownError(stand_down)
                    latest_msg_id = _msg_id(posted) or latest_msg_id
                else:
                    # T-human-terminal-overuse D-1 (Bohr msg-2540 approved by Einstein msg-2539).
                    # A guard-(i) redirect stops on ``StopReason.HUMAN`` when the naysayer was
                    # already consulted in the segment; the current head still says ``NEXT:
                    # <implementer>`` and head_skip Stage 1 will not SKIP that token. Post a
                    # write-back under ``CONDUCTOR_RELAY_AUTHOR`` so the head moves — either to
                    # ``NEXT: human`` (self-terminating for the implementer-authored / unknown-
                    # author cases) or to ``NEXT: <author>`` (author-directed autonomous
                    # correction for the proposer / naysayer cases, at most one per episode).
                    redirect_body = self._render_guard_i_redirect_notice(
                        handoff, latest, messages, stop_reason
                    )
                    if redirect_body is not None:
                        guard_i_redirected = True
                        posted = await self._post_as_conductor_relay(redirect_body)
                        redirect_msg_id = _msg_id(posted)
                        latest_msg_id = redirect_msg_id or latest_msg_id
                    else:
                        latest_msg_id = await self._post_field_stop_notice(
                            handoff, latest, stop_reason, latest_msg_id
                        )
                # D5/D6 (msg-13034 §3, msg-13114): a guard-(i) redirect whose head the Decider
                # evaluated and sent to a person (G3 veto) is the design go awaiting approval, so
                # it stops on GO_GATE. Every other redirect (G1, prefetch-missing, not a
                # naysayer) keeps its HUMAN reason. Pinned by tests/test_conductor_core.py::
                # test_g3_veto_redirect_stops_on_go_gate and
                # ::test_guard_i_redirect_without_decider_keeps_human_reason.
                final_reason = stop_reason
                if (
                    guard_i_redirected
                    and stop_reason is StopReason.HUMAN
                    and self._g3_vetoed_by_decider(head_msg_id)
                ):
                    final_reason = StopReason.GO_GATE
                final_detail = (
                    _human_detail(
                        final_reason,
                        "guard_i_redirect" if guard_i_redirected else "explicit_human",
                    )
                    if final_reason is not StopReason.GO_GATE
                    else None
                )
                if guard_i_redirected and not redirect_msg_id:
                    # EXISTING_POST (msg-11626 D3): the redirect is the stop's explanation; one
                    # that came back without a msg_id cannot be confirmed, so the run exits
                    # non-zero with relay_post_failed=1. Pinned by tests/test_conductor_core.py::
                    # test_guard_i_redirect_without_msg_id_exits_with_relay_post_failed.
                    self._stop(
                        round_index,
                        final_reason,
                        latest_msg_id,
                        forced,
                        forced_saveable,
                        stop_class=self._none_stop_class(handoff, latest, stop_reason),
                        blocked_target=self._blocked_target(handoff, stop_reason),
                        detail=final_detail,
                        relay_post_failed=True,
                    )
                    raise RelayPostFailedError(detail=final_detail or final_reason.value)
                return self._stop(
                    round_index,
                    final_reason,
                    latest_msg_id,
                    forced,
                    forced_saveable,
                    stop_class=self._none_stop_class(handoff, latest, stop_reason),
                    blocked_target=self._blocked_target(handoff, stop_reason),
                    detail=final_detail,
                )
            # T42 stall watchdog (:mod:`.stall`). Only on the first round, because the sweep's
            # count describes the head this launch started on; a later round is on a head this
            # run itself moved. Only where ``_route`` chose a participant to spawn, which is the
            # roster-resolved "AI-addressed" test (msg-4532 §1) — the PR-gate path (a CI wait on
            # one head is legitimate) and every stop above never reach here.
            stalled = await self._stand_down_if_stalled(
                round_index, latest_msg_id, target_identity, forced, forced_saveable
            )
            if stalled is not None:
                return stalled
            # The session first, the forced-consult count after: a spawn that gave up stops the
            # run here, and a consult that never ran must not be reported as one that did.
            handle = sessions.get(target_identity)
            if handle is None:
                spawned = await self._spawn(target_role, target_identity)
                if isinstance(spawned, SpawnClaimRefused):
                    await self._notify_claim_not_taken(spawned, latest)
                    return self._claim_refused_stop(
                        round_index,
                        spawned,
                        latest_msg_id,
                        forced,
                        forced_saveable,
                    )
                if isinstance(spawned, SpawnGaveUp):
                    return self._stop(
                        round_index,
                        StopReason.HUMAN,
                        spawned.notice_msg_id,
                        forced,
                        forced_saveable,
                        detail="spawn_gave_up",
                    )
                handle = spawned
                sessions[target_identity] = handle
            if is_forced:
                forced += 1
                # ``is_saveable`` comes from _route (the single source of truth for the forcing
                # decision), so the shadow metric can never drift from the lever it shadows. Counted
                # always; read it with the lever off to size the potential saving.
                if is_saveable:
                    forced_saveable += 1
            parked = await self._dispatch_recording(
                handle,
                latest,
                messages,
                role=target_role,
                rounds=round_index,
                forced=forced,
                forced_saveable=forced_saveable,
                identity=target_identity,
            )
            if parked is not None:
                return self._stop(
                    round_index,
                    StopReason.HUMAN,
                    parked,
                    forced,
                    forced_saveable,
                    detail="dispatch_parked",
                )
            processed_msg_id = latest_msg_id
        cap_messages = await self._fetch_messages()
        if not cap_messages:
            return self._stop(
                self._max_rounds, StopReason.ROUND_CAP, processed_msg_id, forced, forced_saveable
            )
        return await self._new_notice_stop(
            self._max_rounds,
            StopReason.ROUND_CAP,
            cap_messages[-1],
            forced,
            forced_saveable,
            why=f"1 回の run の上限 ({self._max_rounds} round) に達した (round_cap)",
            last_msg_id=processed_msg_id,
        )

    async def _decider_hook(
        self,
        handoff: Handoff,
        messages: list[dict[str, Any]],
        round_index: int,
        stop_reason: StopReason | None,
        *,
        is_forced: bool,
        target_role: Role | None,
        spawn_blocked: bool,
    ) -> DecisionResult | None:
        """Hand the turn to the Tier-C Decider hook (msg-4180 §4; 2b 4200; 2c 4237/4239/4280).

        Only a ``HandoffKind.HUMAN`` head reaches the hook. The rest of the entry condition is
        decided inside :func:`..decider.hook.run_tierc_hook`: an author-written ``NEXT: human``
        **and** the author's roster role is ``proposer`` / ``implementer`` / ``naysayer``
        (T-decider-tierc-v2 msg-4360 / msg-4382; msg-4237 DECIDED 2c-1 — the rule stop is no
        longer part of it, so an escalation routed to a forced naysayer consult is evaluated
        too). This method lifts the facts the hook cannot see: whether the author wrote
        the handoff themself (a field/body mismatch also resolves to ``HandoffKind.HUMAN`` but is
        a conductor safety valve, not somebody asking the human), and ``_route``'s own outputs —
        ``stop_reason`` / ``is_forced`` / ``target_role`` / ``spawn_blocked`` plus the configured
        naysayer role — from which the hook reads ``routed`` (``stop`` / ``forced_naysayer`` /
        ``spawn_blocked``, msg-4239 / msg-4280; any other combination is logged at ERROR with no
        row) rather than inferring it. ``spawn_blocked`` is ``_route``'s own answer; this method
        does not call :meth:`_spawn_blocked` again (Einstein msg-4279). The hook runs the
        admission gate compute-only (nothing written to the decisions log); under tierc-v2 the
        turn goes to Lexora whether or not the gate produced a result (msg-4380 Δ2). Every
        value passed is read only, never modified.

        Returns the hook's result (``None`` when the Decider was off or not called). Read by
        :meth:`_enforce_tierc_gate` under ``[decider.tierc] mode = "bounce"`` and by
        :meth:`_annotate_tierc` under ``annotate`` / ``bounce`` (2e-2, display only).
        """
        if self._decider is None:
            return None
        # Load-bearing since 2c: the hook's entry no longer checks the rule stop, so a proposer's
        # valid ``NEXT: <role>`` (mismatch_reason None) would otherwise reach ``routed_from_route``
        # and raise RoutingInvariantError. Pinned by
        # test_conductor_proposer_non_human_handoff_never_reaches_routed_mapping.
        if handoff.kind is not HandoffKind.HUMAN:
            return None
        thread_msgs = [
            ThreadMessage(
                msg_id=_msg_id(m),
                author=_author(m),
                content=_content(m),
                parsed_next=parse_next_token(_content(m)),
            )
            for m in messages
        ]
        # The head was resolved to HUMAN (possibly via the structured field with no body line);
        # state its parsed_next as the reserved token so the Decider's own gate agrees.
        head = thread_msgs[-1]
        thread_msgs[-1] = ThreadMessage(
            msg_id=head.msg_id, author=head.author, content=head.content, parsed_next=HUMAN_TOKEN
        )
        return await run_tierc_hook(
            self._decider,
            thread_id=self._thread_ref.thread_id,
            round_index=round_index,
            roster=self._roster,
            messages=thread_msgs,
            stop=stop_reason.value if stop_reason is not None else None,
            is_forced=is_forced,
            target_role=target_role,
            spawn_blocked=spawn_blocked,
            naysayer_role=self._naysayer_role,
            # A positive fact set only where the author named the human (handoff.py), never
            # derived from ``mismatch_reason is None``: that negation would count any future
            # non-mismatch HUMAN escalation as an author request (msg-4861 / msg-4864 U1).
            author_requested_human=handoff.author_requested_human,
            now=datetime.now(UTC),
            # Under enforce the compute-only gate reads the live RETRY store, so the Decider sees
            # the verdict the enforced gate acts on (msg-5143); off keeps ``never_retry``.
            retry_lookup=(
                self._tierc_gate.retry_lookup if self._tierc_gate is not None else never_retry
            ),
            # T-tier-c-six-articles-security-boundary: the author's open holds become the
            # ``tierc-v5-hold`` questions in the same call (msg-9661 §1.1⁵).
            security_holds=[
                HoldRef(hold_id=h.hold_id, held_msg_id=h.held_msg_id, held_basis=h.held_basis)
                for h in self._open_security_holds(messages)
            ],
            **self._etiquette_hook_kwargs(),
        )

    def _etiquette_hook_kwargs(self) -> dict[str, Any]:
        """The etiquette arguments for :func:`run_tierc_hook`; empty under ``off``."""
        if self._etiquette_mode == "off":
            return {}
        # The previous call's decision has been acted on by now: release its notifications.
        self._release_etiquette_delivery()
        delivered = DeliverySignal()
        self._etiquette_delivered = delivered
        deps: EtiquetteDeps | None = None
        if self._etiquette_deps is not None:
            try:
                deps = self._etiquette_deps()
            except Exception:
                # Fail-closed toward the human: no deps → row 3, existing delivery kept.
                logger.warning("etiquette deps unavailable; row 3", exc_info=True)
        return {
            "etiquette_mode": self._etiquette_mode,
            "etiquette": deps,
            "etiquette_delivered": delivered,
        }

    def _release_etiquette_delivery(self, *, aborted: bool = False) -> None:
        """End the pending delivery signal (#799 Obj-1-3, Obj-2-1): delivered at the next hook
        call and after the normal end's stop row, aborted when the run raises. Pinned by
        tests/test_etiquette_conductor.py::test_conductor_releases_delivery_signal."""
        sig, self._etiquette_delivered = self._etiquette_delivered, None
        if sig is None:
            return
        if aborted:
            sig.abort()
        else:
            sig.delivered()

    async def _enforce_tierc_gate(
        self,
        handoff: Handoff,
        latest: dict[str, Any],
        decider_result: DecisionResult | None = None,
        messages: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any] | None:
        """Run the enforced admission gate on a head ``_route`` stopped at the human (2e-1b).

        Returns the posted bounce notice when the head was bounced back to its author, else
        ``None`` — and ``None`` means "stop at the human exactly as with the gate off". Entered only
        for an author-written ``NEXT: human`` (a field/body mismatch is a conductor safety valve,
        not a request) by a proposer / implementer / naysayer — the Decider hook's entry rule
        (:func:`~..decider.hook.is_tierc_entry`), so ``pr-gate-relay``, ``conductor-relay``,
        operator and the human are never gated (msg-5141 condition 3).

        Fail-open (msg-5141 condition 2): an exception from the gate or the log write, a failure
        to render the notice, or a notice that did not land (resolved thread / no ``msg_id``) all
        return ``None``. The gate's rows are written before the notice is posted
        (:meth:`.tierc_gate.TierCGate.admit`).

        **Jev bounce** (``[decider.tierc] mode = "bounce"``, Takahito 2026-10-03). A head the label
        gate *admitted* is bounced once more, by the Decider, when all of these hold: the admission
        was an ordinary label admit (not ``RETRY:`` — one retry always reaches the human — and not
        ``unsure:goal?``), and ``decider_result`` carries an actionable tierc-v2 ``LIKELY_NOT``.
        Anything else — no result, a null / malformed / transport-error outcome, ``UNSURE``,
        ``CONFIRMED`` — reaches the human. The bounce is an ordinary ``BOUNCED`` row
        (:meth:`.tierc_gate.TierCGate.jev_bounce`), redeemed by the same ``RETRY:`` store.
        """
        gate = self._tierc_gate
        if gate is None:
            return None
        if handoff.kind is not HandoffKind.HUMAN or not handoff.author_requested_human:
            return None
        author = _author(latest)
        if not is_tierc_entry(author_requested_human=True, author_role=self._roster_role(author)):
            return None
        try:
            # Read before admit: a bounce below may open a new hold, which this head must not be
            # asked about (it was not in the questions Jev answered).
            holds_before = self._open_security_holds(messages or [])
            decision = gate.admit(
                body=_content(latest),
                author=author,
                thread=self._thread_ref.thread_id,
                msg_id=_msg_id(latest),
                now=datetime.now(UTC),
                released_holds=self._hold_release_ids(messages or []),
            )
            logger.info(
                "tierc_gate decision: msg=%s author=%s verdict=%s rule=%s",
                _msg_id(latest),
                author,
                decision.verdict.value,
                decision.rule,
            )
            if decision.verdict is AdmissionVerdict.BOUNCE:
                body = render_bounce_body(
                    author=author, decision=decision, bounced_msg_id=_msg_id(latest)
                )
            elif decision.rule == "RH-recheck":
                # Always through the per-hold re-check, even if the holds read above came back
                # empty (a read failure): ``admit`` saw a hold, so this head is never let through
                # on the ordinary path (msg-9886 §2, fail-closed).
                held = self._hold_recheck(
                    gate, author, latest, decision, decider_result, holds_before
                )
                if held is None:
                    return None
                body = render_bounce_body(
                    author=author, decision=held, bounced_msg_id=_msg_id(latest)
                )
            else:
                ask_score = self._jev_bounce_score(decision, decider_result)
                if ask_score is None:
                    # Delivered: nothing after the gate bounced it (msg-9650 §4).
                    self._write_escalated(gate, author, latest, decision, [])
                    return None
                retry_uuid = gate.jev_bounce(
                    author=author,
                    label=decision.normalized_label,
                    ask_score=ask_score,
                    thread=self._thread_ref.thread_id,
                    msg_id=_msg_id(latest),
                    now=datetime.now(UTC),
                    body=_content(latest),
                )
                logger.info(
                    "tierc_gate jev bounce: msg=%s author=%s label=%s ask_score=%.3f",
                    _msg_id(latest),
                    author,
                    decision.normalized_label,
                    ask_score,
                )
                body = render_jev_bounce_body(
                    author=author,
                    bounced_msg_id=_msg_id(latest),
                    retry_uuid=retry_uuid,
                    label=decision.normalized_label,
                    ask_score=ask_score,
                )
        except Exception:
            logger.warning(
                "tierc_gate failed on msg=%s; stopping at the human (fail-open)",
                _msg_id(latest),
                exc_info=True,
            )
            return None
        posted = await self._post_as_conductor_relay(body)
        if not _msg_id(posted):
            logger.warning(
                "tierc_gate bounce notice for msg=%s did not land; stopping at the human",
                _msg_id(latest),
            )
            return None
        return posted

    def _annotate_tierc(
        self,
        handoff: Handoff,
        latest: dict[str, Any],
        decider_result: DecisionResult | None,
    ) -> None:
        """Write the digest's Jev line for a head that stops at the human (DECIDED 2e-2).

        Called after ``_route`` and the enforced gate have decided, only when the head stops at
        the human. Entered for an author-written ``NEXT: human`` by a proposer / implementer /
        naysayer (the hook's entry rule), with the Decider in ``annotate`` or ``bounce`` and an
        actionable tierc-v2 verdict of any kind
        (:func:`..decider.annotation.annotation_from_result`).

        **Display only (D20).** Returns nothing and nothing reads the file back into a stop, a
        notice or a route. A write failure is a WARNING: the human still gets the escalation,
        just without the line. Reader: Takahito, through the daily digest
        (``scripts/parked_humans.py --annotations``); no chatroom post, so no fallback surface.
        """
        path = self._tierc_annotations_path
        if path is None or self._decider is None:
            return
        if self._decider.tierc_mode not in ANNOTATING_TIERC_MODES:
            return
        if handoff.kind is not HandoffKind.HUMAN or not handoff.author_requested_human:
            return
        author = _author(latest)
        if not is_tierc_entry(author_requested_human=True, author_role=self._roster_role(author)):
            return
        try:
            annotation = annotation_from_result(
                decider_result,
                project=self._thread_ref.project_id,
                thread_id=self._thread_ref.thread_id,
                msg_id=_msg_id(latest),
                now=datetime.now(UTC),
            )
            if annotation is None:
                return
            append_annotation(path, annotation)
            logger.info(
                "tierc annotation: msg=%s ask_score=%.3f rule=%s",
                annotation.msg_id,
                annotation.ask_score,
                annotation.matched_rule,
            )
        except Exception:
            logger.warning(
                "tierc annotation for msg=%s not written; the escalation is unaffected",
                _msg_id(latest),
                exc_info=True,
            )

    def _jev_bounce_score(
        self, decision: AdmissionDecision, decider_result: DecisionResult | None
    ) -> float | None:
        """The ``ask_score`` to bounce a label-admitted head on, or ``None`` to let it through.

        ``None`` unless the Decider runs in ``bounce`` mode, the admission was an ordinary label
        admit (``R1-*``: not ``RETRY:``, not ``unsure:goal?``) and the result is an actionable
        tierc-v2 ``LIKELY_NOT`` (acting code reads ``actionable_verdict`` only, msg-4184).
        """
        if self._decider is None or self._decider.tierc_mode != "bounce":
            return None
        if decision.verdict is not AdmissionVerdict.ADMIT or not decision.rule.startswith("R1"):
            return None
        if decision.normalized_label not in ADMIT_LABELS:
            return None
        if decider_result is None:
            return None
        av = decider_result.actionable_verdict
        if not isinstance(av, TierCV2Verdict) or av.kind is not TierCVerdictKind.LIKELY_NOT:
            return None
        return av.ask_score

    @property
    def decision_log_counts(self) -> Mapping[str, int]:
        """Decision lines seen this run but not logged, by cause (``malformed`` /
        ``unattributed_author``). A read-only copy."""
        return dict(self._decision_log_counts)

    def _record_decision_lines(self, messages: list[dict[str, Any]]) -> None:
        """Append the ``DECIDED:`` / ``DEFERRED:`` lines of ``messages`` to the decisions log (U4a).

        Every message in the thread is considered, not only the head. If several messages land
        between two ticks (or while no conductor runs), a decision message is no longer the head
        when it is first read, and a head-only scan would never log it (PR #418 gate, finding 1).

        Grammar and allowlist come from :mod:`..tier_c_decisions_log` (msg-5657), the same
        definitions the U4b acceptance scan imports. The author's role is resolved through the
        roster:

        * an author with no roster role (``pr-gate-relay``, ``conductor-relay``, operator, the
          human) is never parsed. If its message has line-start decision lines, it counts once under
          ``unattributed_author``, so a decision line that could not be attributed stays visible;
        * a role outside :data:`DECISION_LOG_AUTHOR_ROLES` (the naysayer, who quotes other authors)
          is skipped without a count;
        * malformed lines from an allowed role are counted under ``malformed`` and not written.

        Each message is classified once per process, so its counts and WARNINGs are emitted once
        rather than once per tick. Writing is idempotent per *entry*: the rows already in the log
        are read once per call and only the missing ones are appended. So a message seen again by a
        later process is not written twice, and a write that failed part-way is completed on the
        next round (PR #418 gate, finding 2). A failure to read or write the log is logged at
        WARNING and does not stop the turn: the audit log observes routing and never gates it.
        """
        log_path = self._decisions_log_path
        if log_path is None:
            return
        for msg in messages:
            msg_id = _msg_id(msg)
            if not msg_id or msg_id in self._decision_msgs_seen:
                continue
            self._decision_msgs_seen.add(msg_id)
            classified = self._classify_decision_message(msg)
            if classified is not None:
                self._decision_writes_pending[msg_id] = classified
        if not self._decision_writes_pending:
            return
        thread = self._thread_ref.thread_id
        try:
            logged = logged_decision_keys(log_path, thread=thread, kinds=EXTRACTED_KEY_KINDS)
        except Exception:
            logger.warning(
                "decision log: reading the log failed; %d message(s) left for the next round",
                len(self._decision_writes_pending),
                exc_info=True,
            )
            return
        load_snapshot = self._snapshot_loader()
        for msg_id, (author, role, scan, marker) in list(self._decision_writes_pending.items()):
            if role is Role.NAYSAYER:
                entries = precedent_violation_entries(
                    scan, author=author, author_role=role, now=datetime.now(UTC), marker=marker
                )
            else:
                entries = decision_log_entries(
                    scan,
                    author=author,
                    author_role=role,
                    now=datetime.now(UTC),
                    marker=marker,
                    load_snapshot=load_snapshot,
                )
            missing = missing_decision_entries(entries, msg_id=msg_id, logged=logged)
            try:
                append_log_entries(
                    log_path,
                    missing,
                    thread=thread,
                    msg_id=msg_id,
                    project=self._thread_ref.project_id,
                )
            except Exception:
                # Kept pending: the next round re-reads the log and writes only what is missing.
                logger.warning(
                    "decision log: writing %d entr(ies) for msg=%s failed",
                    len(missing),
                    msg_id,
                    exc_info=True,
                )
                continue
            del self._decision_writes_pending[msg_id]
            if missing:
                logger.info(
                    "decision log: msg=%s author=%s role=%s wrote %d entr(ies)",
                    msg_id,
                    author,
                    role.value,
                    len(missing),
                )

    def _snapshot_loader(self) -> SnapshotLoader | None:
        """Read precedent snapshots from the injector's state dir, memoised for one round.

        ``None`` without an injector: a citation then records ``no_snapshot_store`` instead of
        resolving (T-discretion-precedents-inject-into-role-turns PR-2).
        """
        injector = self._precedents_injector
        if injector is None:
            return None
        state_dir = injector.state_dir
        cache: dict[str, list[dict[str, Any]]] = {}

        def _load(injected_hash: str) -> list[dict[str, Any]]:
            if injected_hash not in cache:
                cache[injected_hash] = read_snapshot(state_dir, injected_hash)
            return cache[injected_hash]

        return _load

    def _classify_decision_message(self, msg: dict[str, Any]) -> _ClassifiedDecisions | None:
        """``(author, role, scan, marker)`` when ``msg`` has decision lines to write, else
        ``None``. Counts and warns about the lines it cannot write (see
        :meth:`_record_decision_lines`).

        ``marker`` is the post's own ``<!-- precedents: … -->`` line (``None`` when it has none).
        A naysayer's post is classified only when one of its decision lines cites a precedent:
        those lines become ``PRECEDENT_BY_NAYSAYER`` violation rows (rev.2 Obj-1-4); every other
        naysayer line stays unlogged as before
        (``tests/test_precedent_citations.py::test_naysayer_citation_is_a_violation_row_written_once``,
        ``tests/test_precedent_citations.py::test_naysayer_quote_without_citation_still_writes_nothing``).
        """
        msg_id = _msg_id(msg)
        author = _author(msg)
        content = _content(msg)
        scan = scan_decision_lines(content)
        if scan.empty:
            return None
        role = self._roster_role(author)
        if role is None:
            self._decision_log_counts["unattributed_author"] += 1
            logger.warning(
                "decision log: msg=%s author=%r has no roster role; %d decision line(s) not logged "
                "(unattributed_author)",
                msg_id,
                author,
                len(scan.lines) + len(scan.malformed),
            )
            return None
        if role is Role.NAYSAYER and any(line.precedent is not None for line in scan.lines):
            logger.warning(
                "decision log: msg=%s naysayer %s cited a precedent on a decision line; "
                "classified as PRECEDENT_BY_NAYSAYER",
                msg_id,
                author,
            )
            return author, role, scan, parse_precedents_marker(content)
        if role not in DECISION_LOG_AUTHOR_ROLES:
            logger.info(
                "decision log: msg=%s author=%s role=%s is not a decision-log author; skipped",
                msg_id,
                author,
                role.value,
            )
            return None
        if scan.malformed:
            self._decision_log_counts["malformed"] += len(scan.malformed)
            for raw in scan.malformed:
                logger.warning(
                    "decision log: msg=%s author=%s malformed decision line skipped "
                    "(needs '<what> — <reason>'): %r",
                    msg_id,
                    author,
                    raw,
                )
        if not scan.lines:
            return None
        return author, role, scan, parse_precedents_marker(content)

    def _roster_entry(self, author: str) -> tuple[str, Role]:
        """``(roster identity, role)`` for a roster author, matched case-insensitively like
        :meth:`_roster_role`. Only called for an author :func:`is_tierc_entry` admitted."""
        for identity, role in self._roster.items():
            if identity.casefold() == author.casefold():
                return identity, role
        raise KeyError(author)

    async def _push_ownership(self, messages: list[dict[str, Any]]) -> None:
        """B5: hand the routed head to the ownership pusher (T-conductor-pushes-ownership-evidence).

        The synchronous PUT runs in a worker thread, so other coroutines on the loop keep
        progressing while it waits. Pinned by
        tests/test_ownership_push.py::test_conductor_push_ownership_sends_routed_head and
        ::test_conductor_push_ownership_does_not_block_the_loop; the call on the routing path is
        pinned by tests/test_conductor_core.py::
        test_conductor_run_pushes_each_routed_head_and_failure_keeps_routing.

        Trade-off kept on purpose (PR-gate round 3 advisory 4): the round awaits this call
        before it acts on its route, so a slow dashboard adds to that round's latency. The httpx
        timeout bounds each network operation, not the whole PUT. That latency has not been
        measured yet; measure it before adding background delivery.
        """
        if self._ownership_pusher is None or not messages:
            return
        await asyncio.to_thread(
            self._ownership_pusher.push,
            self._thread_ref.project_id,
            self._thread_ref.thread_id,
            messages[-1],
            self._roster,
        )

    def _route(self, handoff: Handoff, messages: list[dict[str, Any]]) -> RouteDecision:
        """Decide who to dispatch (``role is None`` = stop with the returned ``StopReason``).

        Returns a :class:`RouteDecision` (``target_role``, ``target_identity``, ``is_forced``,
        ``is_saveable``, ``spawn_blocked``, ``stop_reason``, all by name); exactly one of
        ``target_role`` / ``stop_reason`` is set. ``is_saveable``
        (the shadow flag) is ``True`` iff this forced consult is on a non-explicit-human terminal (a
        guard-(i) redirect or an ABSENT / Q-A turn) — exactly what
        ``force_naysayer_only_on_explicit_human`` would drop. Deciding it HERE, with the forcing
        logic, keeps it the single source of truth so the counterfactual metric cannot drift from
        the lever it shadows. ``spawn_blocked`` is ``True`` iff this call stopped on the
        :meth:`_spawn_blocked` branch below, and ``False`` on every other exit — decided here for
        the same reason, so the Decider hook reads the stop from the router that made it instead
        of re-deriving it (msg-4280 DECIDED 2c-4). Every field is set by keyword, so the three
        bools cannot be transposed; ``test_route_spawn_blocked_true_only_on_spawn_blocked_exit``
        pins each exit's values. The routing precedence:

        - **guard (i)** — a handoff to the implementer from any non-human author is the
          design→implement Tier-C gate (msg-543): redirect to the human terminal unless carve-out ①
          (a human-authored Tier-C decide) applies. (② PR-gate verdict relay → PR-2b-2; ③ the
          independent naysayer's proceed while the control state is ``run``.)
        - **human terminal** — an explicit ``NEXT: human``, or guard (i)'s redirect: force a single
          naysayer consult if none in this segment (Obj2), else stop at the human.
        - **role** — any other named participant dispatches as named.
        - **none / absent** — settle, or (guard (ii) / Q-A) force a naysayer consult on a
          content-bearing un-routed turn before falling back to the human.
        """
        author = _author(messages[-1])
        author_role = self._roster_role(author)

        # A refused terminal form (design v2.4 §1): stop and say why, before every other branch.
        # Its ``NEXT:`` (a BLOCKED-ON wake) must not be spawned, and it is not an un-routed turn
        # for the guard (ii) consult either — the fix is the author's, in one turn, like a refused
        # ``NEXT: operator``.
        if handoff.malformed is not None:
            logger.info(
                "conductor malformed terminal form: author=%s author_role=%s reason=%s",
                author,
                author_role.value if author_role is not None else None,
                handoff.malformed.value,
            )
            return RouteDecision(
                target_role=None,
                target_identity="",
                is_forced=False,
                is_saveable=False,
                spawn_blocked=False,
                stop_reason=StopReason.MALFORMED_HANDOFF,
            )

        # Spawnability (ADR-2026-09-14-21 D-2 / D-3), decided BEFORE every other branch so it
        # cannot be reached around: an identity whose embodiment is not ``terminal_coding_agent``
        # has no adapter that could run it, and writing one for ``web_ai_chat`` is the ガワ方式
        # ADR-2026-05-31-14 withdrew. The token is checked, not just the resolved roster identity,
        # so a nomination of a non-roster web identity (which resolves to ABSENT, or to an
        # unresolvable field) is caught here rather than falling into the Obj3 fallback and
        # arriving at the human with "NEXT: could not be read" — a true statement that names the
        # wrong cause.
        #
        # The stop is ``StopReason.UNSPAWNABLE_TARGET`` (msg-8709 D2; it was ``HUMAN`` before): the
        # ADR says ``NEXT: Fermi`` is the same stop condition as ``NEXT: human`` — a person has to
        # act — but it is not a decision, and a ``human`` notification read "あなたの判断待ち" with
        # no sign that the request never reached its target. The reason is in the sweep's
        # notification map, so it is still heard. What it deliberately does NOT do is route
        # through :meth:`_human_terminal`, i.e. it does not force an Obj2 naysayer consult first.
        # That consult exists to put an independent review in front of an *un-reviewed agent
        # proposal* before a human approves it; a nomination nobody can start is a routing dead
        # end, not a proposal. Forcing a Gemini call on it would spend the review budget on a turn
        # that has nothing to review, and it would also delay the thread post below by a round.
        if (blocked := self._spawn_blocked(handoff)) is not None:
            identity, embodiment = blocked
            logger.warning(
                "conductor spawn-unavailable target: identity=%s embodiment=%s kind=%s "
                "→ stopping at the human (ADR-2026-09-14-21 D-3)",
                identity,
                embodiment,
                handoff.kind.value,
            )
            return RouteDecision(
                target_role=None,
                target_identity="",
                is_forced=False,
                is_saveable=False,
                spawn_blocked=True,
                stop_reason=StopReason.UNSPAWNABLE_TARGET,
            )

        # Self-handoff (design §6.1): the head hands to its own author. Detected here, before
        # ``spawn_instance``, because one layer down the adapter's self-filter drops the delivery
        # in silence — the session is spawned, ``query()`` is never called, nothing is posted, and
        # the round ends on NO_PROGRESS with no statement of what happened. Measured on
        # spirrow-magickit/T-human-outage-degrade-close-only (head msg-244, author=Bohr,
        # next=Bohr) and spirrow-mindwire/T-scoped-driver-verdict-never-reaches-chatroom (head
        # msg-2775, same shape): 72 retries, no reply, no record, $0 spent and nothing learned.
        #
        # Only ROLE handoffs can self-hand: HUMAN / NONE stop anyway, PR_REVIEW routes by verdict
        # rather than by name, and ABSENT has no target to compare against.
        if handoff.kind is HandoffKind.ROLE and self._is_self_handoff(handoff, author):
            # T-implementer-self-continuation: the one exception — an implementer's CONTINUE in a
            # valid chain. ``None`` = not a continuation; the ordinary stop below.
            continued = self._route_continuation(author, author_role, messages)
            if continued is not None:
                return continued
            logger.warning(
                "conductor self-handoff: author=%s hands to itself (target=%s) "
                "→ stopping for a human, not spawning",
                author,
                handoff.identity,
            )
            return RouteDecision(
                target_role=None,
                target_identity="",
                is_forced=False,
                is_saveable=False,
                spawn_blocked=False,
                stop_reason=StopReason.SELF_HANDOFF,
            )

        # guard (i): design→implement Tier-C gate. The predicate itself lives in
        # :mod:`spirrow_mindwire.routing` (T-operator-board msg-2544 §C-3 single-source extraction);
        # the operator-board's ``R-NEXT-HEIS-GUARD`` transition consults the same import, so the
        # two callers cannot drift. Semantics preserved verbatim from the pre-extraction inline
        # form — carve-out ① (human author), carve-out ③ (attested independent naysayer under
        # RUN); carve-out ② (PR-gate verdict relay) is decided BEFORE this branch via
        # ``HandoffKind.PR_REVIEW`` above (see the fire_pr_review path). Un-attested carve-out ③
        # falls through to ``_human_terminal`` — the pre-existing safe path, no new failure mode.
        # The verdict enum keeps the observations lifted booleans rather than raw objects so a
        # future consumer (the board's transition table) can share the rule without also sharing
        # this module's roster / control / attestation ownership.
        if handoff.kind is HandoffKind.ROLE and handoff.role is self._implementer_role:
            # Pass the attestation observation as a nullary thunk so the predicate — and only
            # the predicate — decides when it must fire (PR-review msg-2554 BLOCKING). The
            # earlier iteration lifted the observation into an eager bool, which forced the
            # caller to re-express carve-out ③'s (naysayer ∧ RUN) short-circuit here just to
            # avoid an unnecessary attestation read; that re-expression put the "which carve-
            # outs consume the attest bit" decision in two places at once. With a thunk, the
            # observation-scope short-circuit becomes ``routing``'s job — Python's ``and``
            # in ``guard_proposer_to_implementer`` reproduces the pre-extraction inline
            # form's scope exactly (``_attested`` is reached only for a non-human naysayer
            # under RUN), and a future carve-out that needs the attest bit for a different
            # role/state combination edits ``routing.py`` only.
            #
            # D-4' (T-pr-2b-3-human-identity-delegate, Takahito "B" decide): G1 / G2 / G3 are
            # thunks for the same reason — the predicate owns when they are read.
            if self._continue_relay_admissible(author, messages):
                # carve-out ④ (T-implementer-self-continuation msg-7879 / msg-7881): a conductor
                # continue relay whose chain runs back, unbroken, to a guard-(i) entry into the
                # implementer. Anything else under this author falls through to the guard.
                assert handoff.identity is not None
                logger.info(
                    "conductor guard-(i) carve-out 4: continue relay -> %s",
                    handoff.identity,
                )
                return RouteDecision(
                    target_role=handoff.role,
                    target_identity=handoff.identity,
                    is_forced=False,
                    is_saveable=False,
                    spawn_blocked=False,
                    stop_reason=None,
                )
            head_id = _msg_id(messages[-1])
            self._g3_close_reason = None
            self._g3_close_head = None
            self._guard_i_closures = None
            self._guard_i_scan = None
            # One G1 scan per route, shared by the verdict thunk and the redirect diagnosis
            # (PR-gate #488 advisory: it used to run twice on a redirect). Still lazy: nothing
            # is scanned unless the predicate reaches G1 or the turn is redirected.
            scan_memo: list[SegmentScan] = []

            def scan_once() -> SegmentScan:
                if not scan_memo:
                    scan_memo.append(self._scan_tier_c_segment(messages))
                return scan_memo[0]

            verdict = guard_proposer_to_implementer(
                author_is_human=self._is_human(author),
                author_is_naysayer=author_role is self._naysayer_role,
                control_state_is_run=self._control_state is ControlState.RUN,
                message_is_attested=lambda: self._attested(messages[-1]),
                segment_declares_tier_c=lambda: scan_once().declares_tier_c,
                naysayer_declared_no_tier_c=lambda: declares_no_tier_c(_content(messages[-1])),
                decider_vetoes=lambda: self._proceed_vetoed_for(head_id),
            )
            if verdict is GuardIVerdict.HONOR:
                assert handoff.identity is not None
                return RouteDecision(
                    target_role=handoff.role,
                    target_identity=handoff.identity,
                    is_forced=False,
                    is_saveable=False,
                    spawn_blocked=False,
                    stop_reason=None,
                )
            self._diagnose_guard_i_redirect(author, author_role, messages, scan_once())
            # guard-(i) redirect is NOT an explicit human handoff: under the cost lever it does not
            # force a consult (explicit_human=False).
            return self._human_terminal(messages, explicit_human=False)

        if (
            handoff.kind is HandoffKind.HUMAN
            and handoff.human_ask is HumanAsk.OPERATOR_WORK
            and stage1_skips(_content(messages[-1]), posted_at=posted_at_of(messages[-1]))
        ):
            # T-next-operator-is-silent D1 (Bohr msg-5930 / msg-5934, Einstein msg-5931 / 5933):
            # a well-formed ``NEXT: operator`` stops here, WITHOUT going through
            # :meth:`_human_terminal`. That method's Obj2 forced consult exists to put a
            # naysayer review in front of an agent's Tier-C proposal; operator work is by
            # construction not Tier-C (``_check_operator`` refuses one that declares a
            # ``TIER-C:``), so there is nothing to review, and the consult's reply would become
            # the new head and bury the task (R2) — the board reads only the head.
            #
            # ``stage1_skips`` bounds the shortcut to heads head_skip parks: an operator handoff
            # that arrived through the ``next_participant`` field on a body with no ``NEXT:
            # operator`` line is LAUNCHed by head_skip, so it keeps the HUMAN path below, whose
            # field-stop notice is what moves that head (a silent stop would relaunch forever).
            logger.info(
                "conductor operator-work terminal: author=%s author_role=%s",
                _author(messages[-1]),
                author_role.value if author_role is not None else None,
            )
            return RouteDecision(
                target_role=None,
                target_identity="",
                is_forced=False,
                is_saveable=False,
                spawn_blocked=False,
                stop_reason=StopReason.OPERATOR_WORK,
            )

        if handoff.kind is HandoffKind.HUMAN:
            # C (T-human-terminal-overuse msg-890 §3): record the TIER-C: <label> the author put
            # on the line above their `NEXT: human` — presence and absence both. This is the
            # calibration input for the pre-registered A2 threshold (>20% ∧ ≥3 uncalled explicit
            # human terminals from proposer disposition turns, in a 14-day / 20-turn window,
            # msg-890 §2). NON-BLOCKING by design: nothing about the routing changes on the tag's
            # presence, absence, or value — if it did the calibrator would be destroying its own
            # calibration (missing labels would stop being observable).
            logger.info(
                "conductor human terminal: author=%s author_role=%s tier_c_label=%s",
                _author(messages[-1]),
                author_role.value if author_role is not None else None,
                handoff.tier_c_label,
            )
            return self._human_terminal(messages, explicit_human=True)

        if handoff.kind is HandoffKind.ROLE:
            assert handoff.role is not None and handoff.identity is not None
            return RouteDecision(
                target_role=handoff.role,
                target_identity=handoff.identity,
                is_forced=False,
                is_saveable=False,
                spawn_blocked=False,
                stop_reason=None,
            )

        if handoff.kind is HandoffKind.NONE:
            # T-next-line-carries-who-not-why Slice 1 (Bohr msg-4718 §1-2): record the STOP:
            # line above the author's `NEXT: none` — present / absent / malformed, plus the typed
            # disposition. MEASUREMENT ONLY, same discipline as the TIER-C tag above: nothing is
            # rejected, nothing is forwarded to magickit, and the route below is identical for
            # every value. `stop_line=absent` is the pre-cutover `unclassified` denominator.
            stop = handoff.stop_line
            # resolve_handoff sets stop_line on every NONE handoff (handoff.py, resolve_handoff).
            assert stop is not None
            logger.info(
                "conductor none terminal: author=%s author_role=%s stop_line=%s "
                "stop_disposition=%s stop_trigger=%s stop_wake=%s stop_raw=%r",
                _author(messages[-1]),
                author_role.value if author_role is not None else None,
                stop.status.presence,
                stop.status.value,
                f"{stop.trigger_arm}:{stop.trigger_operand}"
                if stop.trigger_arm is not None
                else None,
                stop.wake,
                stop.raw,
            )
            return RouteDecision(
                target_role=None,
                target_identity="",
                is_forced=False,
                is_saveable=False,
                spawn_blocked=False,
                stop_reason=StopReason.SETTLED,
            )

        if handoff.operator_fault is not None:
            # D6'''' (msg-5428): a refused ``NEXT: operator`` stops at once and says why, with the
            # correct form in the notice. It is NOT sent through the guard (ii) consult below: the
            # consult would post first and bury the notice, and the fix is the author's to make in
            # one turn (D6').
            return RouteDecision(
                target_role=None,
                target_identity="",
                is_forced=False,
                is_saveable=False,
                spawn_blocked=False,
                stop_reason=StopReason.NO_HANDOFF,
            )

        # ABSENT — guard (ii) / Q-A reversal (msg-542 Demand 2): a content-bearing turn that fails
        # to route still terminates at the human, but a non-naysayer's un-reviewed content must
        # get a naysayer consult first. An empty turn / the naysayer's own turn / the human's own
        # turn falls through to the human fallback (the no-progress guard already separates turns
        # that post nothing; the human carve-out keeps Obj2 from policing the human's own message —
        # e.g. an "approved, go" with no ``NEXT:`` line — symmetric with guard (i) and HUMAN above).
        if (
            not self._force_only_on_explicit_human
            and author_role is not self._naysayer_role
            and not self._is_human(author)
            and _content(messages[-1]).strip()
            and not self._naysayer_consulted(messages)
        ):
            # ABSENT / Q-A is a non-explicit-human terminal → saveable.
            return RouteDecision(
                target_role=self._naysayer_role,
                target_identity=self._naysayer_identity,
                is_forced=True,
                is_saveable=True,
                spawn_blocked=False,
                stop_reason=None,
            )
        return RouteDecision(
            target_role=None,
            target_identity="",
            is_forced=False,
            is_saveable=False,
            spawn_blocked=False,
            stop_reason=StopReason.NO_HANDOFF,
        )

    # -- implementer self-continuation (T-implementer-self-continuation) ------------------------

    def _continuation_link(self, msg: dict[str, Any]) -> Link:
        """Classify one message for :func:`~.continuation.chain_count`."""
        author = _author(msg)
        content = _content(msg)
        if author == CONDUCTOR_RELAY_AUTHOR:
            return Link.CONTINUE_RELAY if is_continue_relay_body(content) else Link.OTHER
        token = parse_next_token(content)
        author_role = self._roster_role(author)
        if author_role is self._implementer_role:
            if (
                token
                and normalize_identity_key(token) == normalize_identity_key(author)
                and find_continue_declaration(content) is not None
            ):
                return Link.CONTINUE_REPORT
            return Link.OTHER
        target_role = self._roster_role(token) if token else None
        if target_role is self._implementer_role and (
            self._is_human(author) or author_role is self._naysayer_role or author == RELAY_AUTHOR
        ):
            # The implementer ran on this handoff only if guard (i) honoured it (carve-outs 1 and
            # 3) or carve-out 2 fired (PR-gate relay); the report right below it shows it ran.
            return Link.ENTRY
        return Link.OTHER

    def _continuation_check_wired(self) -> bool:
        return (
            self._continuation_clone_check is not None or self._slot_continuation_check is not None
        )

    def _judge_continuation(self, messages: list[dict[str, Any]], continue_idx: int) -> None:
        """Condition 4 for the CONTINUE ``messages[continue_idx]``; raises to refuse.

        Slot mode (A4, msg-9400 §3-§4): the ledger check, which raises
        :class:`~spirrow_mindwire.slot_continuation.SlotContinuationRefused`; never the clone
        check or :meth:`_continuation_scope` (#581's machinery is for the shared clone only).
        A CONTINUE posted in this run needs neither: its slot is still this run's.
        Shared clone: the clone check, which raises :class:`DirtyCloneError`.
        """
        if self._slot_continuation_check is not None:
            if self._implementer_dispatched_in_run:
                logger.info("conductor continue (slot mode): posted in this run, slot still held")
                return
            self._slot_continuation_check()
            return
        assert self._continuation_clone_check is not None
        self._continuation_clone_check(self._continuation_scope(messages, continue_idx))

    def _continuation_links(self, messages: list[dict[str, Any]]) -> list[Link]:
        return [self._continuation_link(m) for m in messages]

    def _continuation_scope(
        self, messages: list[dict[str, Any]], continue_idx: int
    ) -> ContinuationScope:
        """D-2' 2 (v2.2): the trigger of the turn that posted CONTINUE ``messages[continue_idx]``.

        Walk back from the message before the report; the first message that handed the thread to
        the implementer is the trigger: its last ``NEXT:`` resolves to the implementer role on the
        roster, or it is a conductor continue relay. Messages that hand to no one in particular
        (notices, other roles' posts) are skipped. ``between_msg_ids`` lets the snapshot lookup
        detect a disagreement with what the dispatcher recorded. No trigger found =
        ``trigger_msg_id=None``, which judges every branch.
        """
        project = self._thread_ref.project_id
        thread_id = self._thread_ref.thread_id
        for i in range(continue_idx - 1, -1, -1):
            msg = messages[i]
            content = _content(msg)
            if _author(msg) == CONDUCTOR_RELAY_AUTHOR:
                hit = is_continue_relay_body(content)
            else:
                token = parse_next_token(content)
                hit = bool(token) and self._roster_role(token or "") is self._implementer_role
            if hit:
                return ContinuationScope(
                    project=project,
                    thread_id=thread_id,
                    trigger_msg_id=_msg_id(msg) or None,
                    between_msg_ids=tuple(
                        _msg_id(m) for m in messages[i + 1 : continue_idx] if _msg_id(m)
                    ),
                )
        return ContinuationScope(project=project, thread_id=thread_id, trigger_msg_id=None)

    def _continue_relay_admissible(self, author: str, messages: list[dict[str, Any]]) -> bool:
        """carve-out 4: is the head a continue relay inside a valid, in-cap chain?"""
        if author != CONDUCTOR_RELAY_AUTHOR or not is_continue_relay_body(_content(messages[-1])):
            return False
        n = relay_chain_count(self._continuation_links(messages))
        if n is None or n > self._continue_cap:
            return False
        # PR #519 gate round 3 Obj-1: condition 4 holds on the recovery path too. A relay left at
        # the head (the run ended after posting it) is re-admitted only if the clone is still
        # clean and pushed; a DirtyCloneError propagates to the ordinary dirty-clone path
        # (loop_runner exit 8), exactly as on the report path. Unwired = fail-closed: the relay
        # is not carve-out 4 and falls through to guard (i).
        if not self._continuation_check_wired():
            logger.warning(
                "conductor continue relay not admitted: reason=clone_check_unwired head=%s",
                _msg_id(messages[-1]),
            )
            return False
        try:
            # The CONTINUE report is the message right below the relay (``report_msg_id``).
            self._judge_continuation(messages, len(messages) - 2)
        except DirtyCloneError as exc:
            if exc.reason is DirtyCloneReason.UNPUSHED:
                # T-dirty-clone-check-disagreement: as on the report path, unpushed work is not a
                # reason to park the shared clone (clone-check cannot release it). The relay is
                # re-admitted, and the relay posted earlier may carry no notice, so the notice
                # rides on this implementer dispatch's input instead (PR #590 gate Obj-3).
                self._unpushed_dispatch_notice = render_unpushed_notice(exc.detail)
                logger.warning(
                    "conductor continue relay re-admitted with unpushed work: n=%d (%s) head=%s",
                    n,
                    exc.detail,
                    _msg_id(messages[-1]),
                )
                self._ledger_admitted(
                    relay_msg_id=_msg_id(messages[-1]), report_msg_id=_msg_id(messages[-2]), n=n
                )
                return True
            logger.warning(
                "conductor continue invalidated: reason=dirty n=%d clone=%s (relay head %s)",
                n,
                exc.reason.value,
                _msg_id(messages[-1]),
            )
            self._ledger_attempt(
                _msg_id(messages[-1]),
                AttemptOutcome.RELAY_RECOVERED_DIRTY,
                n=n,
                clone=exc.reason.value,
            )
            raise
        # Every admission condition, the clone check included, has passed: the relay is admitted
        # (Einstein, the go on msg-7973). Keyed on the relay's id, so a relay re-admitted after
        # another restart stays one row.
        self._ledger_admitted(
            relay_msg_id=_msg_id(messages[-1]), report_msg_id=_msg_id(messages[-2]), n=n
        )
        return True

    def _route_continuation(
        self, author: str, author_role: Role | None, messages: list[dict[str, Any]]
    ) -> RouteDecision | None:
        """The CONTINUE exception to the self-handoff stop; ``None`` = the ordinary SELF_HANDOFF.

        An admitted or capped continuation is stashed on ``self._continuation`` for ``run`` to
        act on (post the relay, or the cap notice). A dirty clone re-raises the clone check's
        :class:`DirtyCloneError`, so the run ends on the ordinary dirty-clone path
        (``loop_runner`` exit 8) with no relay posted (msg-7883 test 5). Unpushed commits alone
        do not (T-dirty-clone-check-disagreement): the relay carries a notice naming them, and
        over the cap the thread stops at the human.
        """
        if author_role is not self._implementer_role:
            return None
        body = find_continue_declaration(_content(messages[-1]))
        if body is None:
            return None
        n = chain_count(self._continuation_links(messages))
        refusals: list[DirtyCloneError] = []
        unpushed: list[DirtyCloneError] = []

        def clone_is_clean() -> bool:
            if not self._continuation_check_wired():
                return False
            try:
                self._judge_continuation(messages, len(messages) - 1)
            except DirtyCloneError as exc:
                if exc.reason is DirtyCloneReason.UNPUSHED:
                    # T-dirty-clone-check-disagreement: unpushed branches are this thread's work,
                    # not a fault of the shared clone. Raising here parked the whole repo, but the
                    # wrapper's ``clone-check`` never judges pushed-ness, so it released the repo
                    # on the next tick and the same CONTINUE was refused again — every ~3 min for
                    # ~18 h on 2026-11-18/19. The implementer is told instead (relay notice), and
                    # over the cap the thread goes to the human, never to the proposer.
                    unpushed.append(exc)
                    return True
                refusals.append(exc)
                return False
            return True

        verdict = continuation_admissible(
            head_author_is_implementer=True,
            chain_n=n,
            cap=self._continue_cap,
            clone_is_clean=clone_is_clean,
        )
        logger.info(
            "conductor continue %s/%d verdict=%s author=%s head=%s",
            n if n is not None else "-",
            self._continue_cap,
            verdict.value,
            author,
            _msg_id(messages[-1]),
        )
        if verdict is ContinueVerdict.NO_CHAIN:
            return None
        assert n is not None
        if verdict is ContinueVerdict.DIRTY:
            logger.warning(
                "conductor continue invalidated: reason=dirty n=%d clone=%s",
                n,
                refusals[0].reason.value if refusals else "clone_check_unwired",
            )
            if refusals:
                self._ledger_attempt(
                    _msg_id(messages[-1]),
                    AttemptOutcome.DIRTY,
                    n=n,
                    clone=refusals[0].reason.value,
                )
                raise refusals[0]
            return None
        clone_notice = render_unpushed_notice(unpushed[0].detail) if unpushed else ""
        if unpushed:
            logger.warning(
                "conductor continue with unpushed work: n=%d verdict=%s (%s) — %s",
                n,
                verdict.value,
                unpushed[0].detail,
                "handed back to the implementer"
                if verdict is ContinueVerdict.ADMIT
                else "cap: to the human",
            )
        if verdict is ContinueVerdict.CAP:
            self._ledger_attempt(
                _msg_id(messages[-1]),
                AttemptOutcome.CAP,
                n=n,
                clone=DirtyCloneReason.UNPUSHED.value if unpushed else None,
            )
        self._continuation = (
            verdict,
            ContinuePlan(
                n=n,
                cap=self._continue_cap,
                continue_body=body,
                implementer=author,
                clone_notice=clone_notice,
            ),
        )
        # Placeholder: ``run`` acts on ``self._continuation`` before reading this decision.
        return RouteDecision(
            target_role=None,
            target_identity="",
            is_forced=False,
            is_saveable=False,
            spawn_blocked=False,
            stop_reason=StopReason.SELF_HANDOFF,
        )

    def _ledger_admitted(self, *, relay_msg_id: str, report_msg_id: str, n: int) -> None:
        """Write a ``continue_admitted`` row; a failure is a WARNING, never a routing change."""
        path = self._continuation_ledger_path
        if path is None or not relay_msg_id:
            return
        try:
            record_admitted(
                path,
                project=self._thread_ref.project_id,
                thread=self._thread_ref.thread_id,
                relay_msg_id=relay_msg_id,
                report_msg_id=report_msg_id,
                n=n,
                cap=self._continue_cap,
            )
        except Exception:
            logger.warning(
                "continuation ledger: writing continue_admitted relay=%s failed",
                relay_msg_id,
                exc_info=True,
            )

    def _ledger_attempt(
        self, msg_id: str, outcome: AttemptOutcome, *, n: int, clone: str | None = None
    ) -> None:
        """Write a ``continue_attempt`` row; a failure is a WARNING, never a routing change."""
        path = self._continuation_ledger_path
        if path is None or not msg_id:
            return
        try:
            record_attempt(
                path,
                project=self._thread_ref.project_id,
                thread=self._thread_ref.thread_id,
                msg_id=msg_id,
                outcome=outcome,
                n=n,
                cap=self._continue_cap,
                clone=clone,
            )
        except Exception:
            logger.warning(
                "continuation ledger: writing continue_attempt outcome=%s msg=%s failed",
                outcome.value,
                msg_id,
                exc_info=True,
            )

    def _proposer_identity(self) -> str | None:
        for identity, role in self._roster.items():
            if role is Role.PROPOSER:
                return identity
        return None

    async def _act_on_continuation(
        self,
        continuation: tuple[ContinueVerdict, ContinuePlan],
        sessions: dict[str, SessionHandle],
        messages: list[dict[str, Any]],
        latest_msg_id: str,
        *,
        round_index: int,
        forced: int,
        forced_saveable: int,
    ) -> ConductorOutcome | None:
        """Post the continue relay and dispatch the implementer on it, or post the cap notice.

        Reader / fallback surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): the relay's reader is
        the implementer (the proposer, for the cap notice), through this thread. When the thread
        is resolved the post returns an empty msg_id and the run stops on SELF_HANDOFF with
        nothing posted - disposition (3), fail loudly: the stop reason reaches the tick log.
        ``None`` = acted; ``run`` goes on to the next round.
        """
        verdict, plan = continuation
        if verdict is ContinueVerdict.CAP and plan.clone_notice:
            # Over the cap with work that exists only in this clone: the proposer cannot fetch
            # it (PR #519 gate Obj-1), and parking the repo cannot be released by clone-check
            # (T-dirty-clone-check-disagreement). A person decides.
            body = (
                f"Conductor stop — continue_cap ({plan.n}/{plan.cap}) with unpushed work\n\n"
                f"`{plan.implementer}` の自己継続が上限 {plan.cap} 回を超えましたが、"
                f"作業がまだ共有 clone にしかありません。\n\n"
                f"{plan.clone_notice}\n\n"
                f"最後の CONTINUE: {plan.continue_body or EMPTY_BODY_PLACEHOLDER}\n\n"
                f"NEXT: {HUMAN_TOKEN}"
            )
            logger.warning(
                "conductor continue stop: reason=continue_cap_unpushed n=%d cap=%d -> %s",
                plan.n,
                plan.cap,
                HUMAN_TOKEN,
            )
            posted = await self._post_as_conductor_relay(body)
            stop_at = _msg_id(posted) or latest_msg_id
            reason = StopReason.HUMAN if _msg_id(posted) else StopReason.SELF_HANDOFF
            return self._stop(
                round_index,
                reason,
                stop_at,
                forced,
                forced_saveable,
                detail=_human_detail(reason, "explicit_human"),
            )
        if verdict is ContinueVerdict.CAP:
            proposer = self._proposer_identity() or HUMAN_TOKEN
            body = (
                f"Conductor stop — continue_cap ({plan.n}/{plan.cap})\n\n"
                f"`{plan.implementer}` の自己継続が上限 {plan.cap} 回を超えました"
                f"（この連鎖で {plan.n} 回目の CONTINUE）。"  # noqa: RUF001
                f"分割上限に達した。設計側で切り直せ。\n\n"
                f"最後の CONTINUE: {plan.continue_body or EMPTY_BODY_PLACEHOLDER}\n\n"
                f"NEXT: {proposer}"
            )
            logger.warning(
                "conductor continue stop: reason=continue_cap n=%d cap=%d -> %s",
                plan.n,
                plan.cap,
                proposer,
            )
            posted = await self._post_as_conductor_relay(body)
            if not _msg_id(posted):
                return self._stop(
                    round_index, StopReason.SELF_HANDOFF, latest_msg_id, forced, forced_saveable
                )
            return None
        posted = await self._post_as_conductor_relay(plan.relay())
        if not _msg_id(posted):
            return self._stop(
                round_index, StopReason.SELF_HANDOFF, latest_msg_id, forced, forced_saveable
            )
        logger.info("conductor continue %d/%d relay=%s", plan.n, plan.cap, _msg_id(posted))
        # The clone check passed in ``_route_continuation`` and the relay now exists: admitted.
        self._ledger_admitted(relay_msg_id=_msg_id(posted), report_msg_id=latest_msg_id, n=plan.n)
        return await self._dispatch_implementer(
            sessions,
            plan.implementer,
            posted,
            with_appended_trigger(messages, posted),
            round_index=round_index,
            forced=forced,
            forced_saveable=forced_saveable,
        )

    def _spawn_blocked(self, handoff: Handoff) -> tuple[str, str] | None:
        """``(identity, embodiment)`` when ``handoff`` names a target that must not be spawned.

        Pure, and the single definition of the rule: :meth:`_route` acts on it and
        :meth:`_terminal_notice` re-derives the same answer to write the thread record, so the
        two can never disagree about why a turn stopped.

        ``handoff.identity`` (the roster's canonical spelling) is preferred over ``handoff.token``
        (what the author typed) when both are present, but the token is what makes the check work
        for an identity that is deliberately NOT in the roster — which is the normal case for a
        web identity, since a roster entry means "this daemon drives this persona".
        """
        if handoff.kind in (HandoffKind.NONE, HandoffKind.PR_REVIEW) or handoff.malformed:
            return None
        name = handoff.identity or handoff.token or ""
        embodiment = blocked_embodiment(name, self._embodiments)
        return None if embodiment is None else (name, embodiment)

    def _blocked_target(self, handoff: Handoff, reason: StopReason) -> str | None:
        """The ``blocked_target=`` value for the stop line, or ``None`` when it carries none.

        Only on :attr:`StopReason.UNSPAWNABLE_TARGET`, and only the ADR-2026-05-29-11 partition
        key of the blocked identity (``Fermi`` / ``fermi`` → ``fermi``; msg-8707 v0.4 item 1),
        never the token as the author typed it. A key holds no whitespace by construction, and
        :func:`normalize_embodiment_table` refuses a key holding ``=`` at load, so the value
        cannot break the line's ``key=value`` shape. A typo such as ``NEXT: Fermii`` is not in
        the embodiment table, so it never reaches this stop (it is ``IDENTITY_UNRESOLVED``).
        """
        if reason is not StopReason.UNSPAWNABLE_TARGET:
            return None
        blocked = self._spawn_blocked(handoff)
        if blocked is None:
            return None
        return normalize_identity_key(blocked[0]) or None

    def _is_self_handoff(self, handoff: Handoff, author: str) -> bool:
        """Does ``handoff`` hand back to ``author``?

        Compared on ADR-2026-05-29-11 partition keys, not raw strings: ``Bohr`` handing to
        ``bohr`` is the same self-handoff, and the adapter's own self-filter one layer down
        compares instance ids that have been through the same normalisation on the way in.
        A comparison that missed on case would leave exactly the silent path this check exists
        to close.
        """
        target = handoff.identity or ""
        if not target or not author:
            return False
        return normalize_identity_key(target) == normalize_identity_key(author)

    def _terminal_notice(self, handoff: Handoff, author: str, reason: StopReason) -> str | None:
        """The body to leave in the thread for a stop a reader could not otherwise explain.

        ``None`` for every stop that already explains itself: ``NEXT: human`` is the author's own
        statement, ``NEXT: none`` is a settle, NO_HANDOFF is visible in the head the human is
        about to read, and CI_WAIT posts nothing by design (§5.2A.5).

        The two that DO need a record are the two this change adds, and for the same reason: the
        thread's own text says a participant was nominated, and the truth is that nobody was
        started. Without a line saying so, the human opens a thread whose last message asks for
        work and finds no evidence that anything happened at all — which is what "静かに止まる"
        cost on the two measured threads.

        The body ends on ``NEXT: human`` deliberately. It is the honest handoff (a person has to
        act), and it is also what parks the sweep: ``head_skip``'s Stage 1 SKIPs a head whose
        token is a stop token, so this post ends the retry loop instead of becoming its next
        input.
        """
        if reason is StopReason.MALFORMED_HANDOFF and handoff.malformed is not None:
            return malformed_notice(handoff.malformed)
        if reason is StopReason.SELF_HANDOFF:
            return (
                f"Conductor stop — 自己ハンドオフ (author == next)\n\n"
                f"head の author は `{author}` で、その `NEXT:` も "
                f"`{handoff.identity}` を指しています。"
                f"自分自身へのハンドオフは進行しません "
                f"(セッションを起こしても、配送側の自己フィルタが自分の投稿を落とすため"
                f"何も起きない)。\n\n"
                f"∴ spawn せず、人間の介入が必要な停止として扱いました。\n\n"
                f"次にやること: このスレッドの head に、別の参加者を指す `NEXT:` を書くか、"
                f"`NEXT: human` で明示的に預けてください。head が動くまでループは再開しません。\n\n"
                f"NEXT: {HUMAN_TOKEN}"
            )
        blocked = self._spawn_blocked(handoff)
        if blocked is not None:
            identity, embodiment = blocked
            return (
                f"Conductor stop — spawn できない identity への handoff\n\n"
                f"`NEXT:` は `{identity}` を指していますが、この identity の稼働形態は "
                f"`{embodiment}` で、Conductor が起動できるのは `terminal_coding_agent` だけです "
                f"(ADR-2026-09-14-21 D-2 / D-3)。\n\n"
                f"∴ spawn せず、`NEXT: human` と同じ停止として扱いました。"
                f"これは特例ではなく、adapter を持たない稼働形態すべてに適用される一般則です。\n\n"
                f"依頼は `{identity}` に配送されていません。\n\n"
                f"次にやること: `{identity}` に依頼する内容であれば、その本人が投稿してから"
                f"スレッドを進めてください。\n\n"
                f"NEXT: {HUMAN_TOKEN}"
            )
        if reason is StopReason.NO_HANDOFF and handoff.operator_fault is not None:
            return _operator_fault_notice(handoff.operator_fault)
        if (
            reason is StopReason.NO_HANDOFF
            and handoff.kind is HandoffKind.ABSENT
            and handoff.role_alias_unresolved
        ):
            return (
                f"Conductor stand-down — role 名の宛先が 1 人に決まりません\n\n"
                f"head の `NEXT:` は role 名 `{handoff.token}` を指していますが、この project の "
                f"roster ではこの role を持つ identity が 1 人ではありません (0 人または複数)。"
                f"\n\n∴ 誰も spawn せず、人間の介入が必要な停止として扱いました "
                f"(`conductor.stand_down` reason=identity_role_ambiguous)。\n\n"
                f"次にやること: `NEXT:` を identity 名 (persona 名) で書き直してください。"
                f"head が動くまでループは再開しません。\n\n"
                f"NEXT: {HUMAN_TOKEN}"
            )
        if reason is StopReason.NO_HANDOFF and handoff.kind is HandoffKind.ABSENT and handoff.token:
            # T44 (Einstein msg-4548 / Bohr msg-4569 異議 1): ``NEXT: Bohrr`` — the head names a
            # target, so a reader of the head believes someone was started. Without this line the
            # thread just stops; that is the silent stop T44 exists to remove.
            return (
                f"Conductor stand-down — `NEXT:` の宛先が解決できません\n\n"
                f"head の `NEXT:` は `{handoff.token}` を指していますが、これは roster の参加者"
                f"でも `human` / `none` / `pr-review` でもありません (typo の可能性があります)。"
                f"\n\n∴ 誰も spawn せず、人間の介入が必要な停止として扱いました "
                f"(`conductor.stand_down` unresolved=identity)。\n\n"
                f"次にやること: 正しい参加者名で `NEXT:` を書き直すか、`NEXT: human` で"
                f"明示的に預けてください。head が動くまでループは再開しません。\n\n"
                f"NEXT: {HUMAN_TOKEN}"
            )
        return None

    async def _post_field_stop_notice(
        self,
        handoff: Handoff,
        latest: dict[str, Any],
        stop_reason: StopReason,
        latest_msg_id: str,
    ) -> str:
        """Move a head the conductor stopped on its FIELD but head_skip launched on its BODY.

        T-role-body-field-divergence-relaunch (Bohr msg-5855 / msg-5857 / msg-5859, design approved
        by Einstein msg-5858). head_skip reads only the body's ``NEXT:``; the conductor routes by
        the structured ``next_participant`` field first. When the field stops the run (``HUMAN``
        or ``SETTLED``) and the body is not a token head_skip SKIPs, nothing used to be posted: the
        head kept saying e.g. ``NEXT: Bohr``, and every tick relaunched it into the same quiet
        park. Invariant pinned here: **a head head_skip LAUNCHes always gets a notice that moves
        it.**

        D2 — called only when neither :meth:`_terminal_notice` nor the guard-(i) redirect posted,
        and fires only when all three hold:

        - ``stop_reason`` is ``HUMAN`` or ``SETTLED`` (every field-driven stop is one of the two);
        - the field is set (:func:`_next_participant` reads the FIELD, never the body), so the
          field-less NO_HANDOFF case stays out of scope by construction;
        - :func:`.head_skip.stage1_skips` says head_skip does NOT skip the body — the predicate
          head_skip itself uses, so the boundary cannot drift between the two (D1).

        D3 — two notice kinds:

        - **N1** (``mismatch_reason`` set): a routing stand-down. A ``conductor.stand_down`` event
          (``unresolved=identity``, reason = the mismatch reason) is emitted, its stop marker sits
          above the final ``NEXT: human``, and a notice that does not land raises
          :class:`StandDownError` (exit 3), like every other stand-down.
        - **N2** (field ``human`` / ``none`` won over a body that named nothing routable): the
          conductor copies the field's decision onto the head. No marker; the board reads it as a
          decision / settle (D7). A notice that does not land is logged at ERROR and the run stops
          as before (exit 0) — the handling the self-handoff / spawn-blocked notices get.

        Returns the ``last_msg_id`` for the stop: the posted notice's id, else ``latest_msg_id``.

        Producer declaration (OBL-CHATROOM-PRODUCER-READER-SURFACE):

        - Intended reader: the human who owns the target thread (N1: realign the field and the
          body and repost; N2: the decision the field already stated), and head_skip on the next
          tick, which reads the final control line (``NEXT: human`` / ``STOP: done``) and SKIPs.
        - Fallback when the thread is gone: disposition **(3) fail loudly**. ``_post_as_relay``
          turns a :class:`ThreadResolvedError` into an empty ``msg_id``. N1 then raises
          :class:`StandDownError` (non-zero exit → wrapper quarantine + Discord); N2 logs at ERROR
          into the run log the wrapper keeps. Nothing is posted into any other thread.
        """
        field = _next_participant(latest)
        body = _content(latest)
        if (
            stop_reason not in (StopReason.HUMAN, StopReason.SETTLED)
            or field is None
            or stage1_skips(body, posted_at=posted_at_of(latest))
        ):
            return latest_msg_id
        body_target = parse_next_token(body)
        body_label = f"`NEXT: {body_target}`" if body_target else "`NEXT:` 行なし"
        if handoff.mismatch_reason is not None:
            reason = (
                StandDownReason.FIELD_BODY_DIVERGENCE
                if handoff.mismatch_reason is MismatchReason.TARGET_DIVERGENCE
                else StandDownReason.FIELD_UNRESOLVABLE
            )
            stand_down = stand_down_event(
                unresolved=UnresolvedItem.IDENTITY,
                reason=reason,
                project=self._thread_ref.project_id,
                thread=self._thread_ref.thread_id,
                detail=(
                    f"next_participant field {field!r} vs body NEXT target {body_target!r} "
                    f"({handoff.mismatch_reason.value})"
                ),
            )
            emit_stand_down(stand_down)
            cause = (
                "field と本文が別の宛先を指しています"
                if reason is StandDownReason.FIELD_BODY_DIVERGENCE
                else "field の値が参加者にも sentinel にも解決できません"
            )
            notice = _with_stop_marker(
                "Conductor stand-down — `next_participant` field と本文の `NEXT:` が"
                "食い違っています\n\n"
                f"- field の値: `{field}`\n"
                f"- 本文の宛先: {body_label}\n"
                f"- 理由: `{reason.value}` ({cause})\n\n"
                "Conductor は field を優先して止まりましたが、sweep は本文だけを読むため、"
                "このままでは同じ head を起動し続けます。∴ 誰も spawn せず、"
                "人間の介入が必要な停止として扱いました。\n\n"
                "次にやること: field と本文の `NEXT:` を同じ宛先に揃えて投稿し直してください。"
                "head が動くまでループは再開しません。\n\n"
                f"NEXT: {HUMAN_TOKEN}",
                stand_down,
            )
            posted = await self._post_as_relay(notice)
            posted_id = _msg_id(posted)
            if not posted_id:
                raise StandDownError(stand_down)
            return posted_id
        # T-done-disposition-auto-close boundary 3 (Bohr msg-8328 §2 3-B): a settle is copied as
        # the terminal form ``STOP: done`` (no NEXT line after it), a human stop as
        # ``NEXT: human``. The notice is posted as conductor-relay, which holds no role, so this
        # ``STOP: done`` classifies and notifies but never closes the thread (Conclair (e) /
        # magickit ``role_not_eligible``, msg-8182).
        terminal = (
            f"STOP: {STOP_DONE}" if stop_reason is StopReason.SETTLED else f"NEXT: {HUMAN_TOKEN}"
        )
        notice = (
            "Conductor stop — `next_participant` field の判断を head に書き写します\n\n"
            f"この投稿の field は `{field}` で、本文は {body_label} です。Conductor は field に"
            "従って止まりましたが、sweep は本文だけを読むため、このままでは同じ head を"
            "起動し続けます。field の判断をそのまま最終行に書き写します。\n\n"
            f"{terminal}"
        )
        posted = await self._post_as_relay(notice)
        posted_id = _msg_id(posted)
        if not posted_id:
            logger.error(
                "conductor field-stop notice did not land in thread %r (field=%r, body=%r); "
                "stopping without moving the head",
                self._thread_ref.thread_id,
                field,
                body_target,
            )
            return latest_msg_id
        return posted_id

    def _identity_stand_down(
        self, handoff: Handoff, reason: StopReason, spawn_blocked: bool
    ) -> Event | None:
        """The ``conductor.stand_down`` event for a stop caused by an unresolved identity.

        Reads the decision ``_route`` already made rather than re-deriving it (no parallel
        identity check, msg-4569): ``spawn_blocked`` is the router's own flag, and the unknown
        target is the NO_HANDOFF stop on a head whose ``NEXT:`` named *something* (``token`` set)
        that is neither a roster participant nor a sentinel. A head with no ``NEXT:`` at all is
        not an identity failure — nothing was named — and stays out of this vocabulary.
        """
        project = self._thread_ref.project_id
        thread = self._thread_ref.thread_id
        if spawn_blocked:
            blocked = self._spawn_blocked(handoff)
            name, embodiment = blocked if blocked is not None else (handoff.token or "", "?")
            return stand_down_event(
                unresolved=UnresolvedItem.IDENTITY,
                reason=StandDownReason.IDENTITY_NOT_SPAWNABLE,
                project=project,
                thread=thread,
                detail=f"NEXT target {name!r} has embodiment {embodiment!r} (no adapter)",
            )
        if reason is StopReason.NO_HANDOFF and handoff.operator_fault is not None:
            return stand_down_event(
                unresolved=UnresolvedItem.IDENTITY,
                reason=StandDownReason(handoff.operator_fault.value),
                project=project,
                thread=thread,
                detail=f"NEXT: {OPERATOR_TOKEN} refused ({handoff.operator_fault.value})",
            )
        if (
            reason is StopReason.NO_HANDOFF
            and handoff.kind is HandoffKind.ABSENT
            and handoff.role_alias_unresolved
        ):
            return stand_down_event(
                unresolved=UnresolvedItem.IDENTITY,
                reason=StandDownReason.IDENTITY_ROLE_AMBIGUOUS,
                project=project,
                thread=thread,
                detail=(
                    f"NEXT target {handoff.token!r} is a role name held by zero or several "
                    "roster identities"
                ),
            )
        if reason is StopReason.NO_HANDOFF and handoff.kind is HandoffKind.ABSENT and handoff.token:
            return stand_down_event(
                unresolved=UnresolvedItem.IDENTITY,
                reason=StandDownReason.IDENTITY_UNRESOLVED,
                project=project,
                thread=thread,
                detail=f"NEXT target {handoff.token!r} is not a roster participant or a sentinel",
            )
        return None

    def _human_terminal(
        self, messages: list[dict[str, Any]], *, explicit_human: bool = True
    ) -> RouteDecision:
        """Resolve a turn that terminates at the human (explicit ``NEXT: human`` or a guard (i)
        redirect): force one naysayer consult if none has happened in this segment (Obj2 —
        consultation, not veto), otherwise stop at the human for the Tier-C decision.

        The forced consult protects the Tier-C gate from *un-reviewed agent* proposals, so it is
        skipped when the latest message is the naysayer's own or the **human's own** — Obj2 must
        not police the human's own instructions (e.g. an explicit ``NEXT: human``). This mirrors
        guard (i)'s ``self._is_human(author) or author_role is self._naysayer_role`` carve-out.
        """
        author = _author(messages[-1])
        author_role = self._roster_role(author)
        if (
            (explicit_human or not self._force_only_on_explicit_human)
            and author_role is not self._naysayer_role
            and not self._is_human(author)
            and not self._naysayer_consulted(messages)
        ):
            # ``is_saveable`` = NOT an explicit ``NEXT: human`` (a guard-(i) redirect, where _route
            # called us with explicit_human=False). This branch IS reachable with the lever OFF: the
            # condition above is ``explicit_human OR not self._force_only_on_explicit_human``, so it
            # fires for explicit_human=False too. An explicit human handoff (explicit_human=True) is
            # kept (not saveable). Covered by test_forced_naysayer_saveable_counts_guard_i_redirect.
            return RouteDecision(
                target_role=self._naysayer_role,
                target_identity=self._naysayer_identity,
                is_forced=True,
                is_saveable=not explicit_human,
                spawn_blocked=False,
                stop_reason=None,
            )
        return RouteDecision(
            target_role=None,
            target_identity="",
            is_forced=False,
            is_saveable=False,
            spawn_blocked=False,
            stop_reason=StopReason.HUMAN,
        )

    async def _read_control(self) -> ControlState:
        """Refresh the project's loop control state for this round and report what we act on.

        The observed write-back happens **before** the caller acts on the state, and for ``hold``
        as much as for the others: a hold that the loop has actually seen is exactly the fact the
        operator's dashboard is waiting for, so it must not be skipped on the path that stops.

        With no control plane wired (``self._control is None``) the state stays at
        :data:`~spirrow_mindwire.conductor.control.BASELINE_CONTROL_STATE` — deliberately *not* the
        fail-safe value, because "no control source configured" is a different fact from "the
        control source is unreachable": the former is the pre-inversion behaviour, the latter stops
        the loop.
        """
        self._summon_yield_to = None
        if self._control is None:
            return self._control_state
        snapshot = await self._control.read_snapshot()
        state = snapshot.state
        owner_summon: ActiveSummon | None = None
        if state is not ControlState.HOLD and self._summon_owner_project:
            # The owning project's Summon (v1.1 指摘 2, msg-6745). Its transport failing is
            # fail-open — this run then sees only its own project's Summon (msg-6743 §3) — but a
            # malformed ``active_summon`` fails safe to HOLD, as the own project's does.
            malformed, owner_summon = await self._read_owner_summon()
            if malformed:
                state = FAILSAFE_CONTROL_STATE
        self._control_state = state
        await self._control.report_observed(state)
        if state is not ControlState.HOLD:
            self._summon_yield_to = summon_yield_decision(
                project=self._thread_ref.project_id,
                thread_id=self._thread_ref.thread_id,
                own_summon=snapshot.summon,
                owner_project=self._summon_owner_project,
                owner_summon=owner_summon,
            )
        return state

    async def _read_owner_summon(self) -> tuple[bool, ActiveSummon | None]:
        """``(malformed, summon)`` for the owning project. Unreadable = ``(False, None)``."""
        if self._summon_owner_control is None:
            return False, None
        payload = await self._summon_owner_control.fetch()
        if payload is None:
            return False, None
        read = parse_active_summon(payload)
        if read.kind is SummonReadKind.MALFORMED:
            logger.warning(
                "loop control: owner project %r has a malformed active_summon — failing safe to %s",
                self._summon_owner_project,
                FAILSAFE_CONTROL_STATE.value,
            )
            return True, None
        return False, read.summon

    def _segment_declares_tier_c(self, messages: list[dict[str, Any]]) -> bool:
        """D-4' G1: has anyone declared a Tier-C since the human last spoke?

        Scans newest → oldest and stops at the most recent message authored by the human
        (:meth:`_is_human`, the carve-out ① test) — the ONLY reset boundary (Bohr msg-4858 §2,
        after Einstein msg-4857's edge case: an implementer failure/return must not erase a
        declaration). Implementer, proposer, naysayer and conductor-relay messages are all scanned
        and none of them resets. With no human message in the thread, the whole thread is scanned.
        Any ``TIER-C: <label>`` line (``other:`` included, :func:`.handoff.declares_tier_c`) makes
        it ``True`` — and it stays ``True`` on every later turn until the human speaks (latch).

        The human boundary is author-string trust, the same D-3 environment trust model as
        :meth:`_is_human` (msg-598 Q2=yes, re-accepted for G1 in msg-4858 §2).

        The one exception to the latch (T-guard-i-latches-on-discharged-tierc-line msg-7202 §2
        (a) / msg-7204): a ``TIER-C-RESOLVED: <msg-id> decided-by=<human> on=YYYY-MM-DD`` line
        posted by a configured ``tier_c_recorders`` author, NEWER than the declaration it names,
        discharges that one declaration. The rule lives in
        :func:`.tier_c_segment.scan_tier_c_segment` so the read-only census applies the same one.
        """
        return self._scan_tier_c_segment(messages).declares_tier_c

    def _scan_tier_c_segment(self, messages: list[dict[str, Any]]) -> SegmentScan:
        """The G1 scan with this conductor's human test and recorder list."""
        return scan_tier_c_segment(
            messages,
            is_human=self._is_human,
            recorders=self._tier_c_recorders,
            role_of=self._roster_role,
        )

    def _diagnose_guard_i_redirect(
        self,
        author: str,
        author_role: Role | None,
        messages: list[dict[str, Any]],
        scan: SegmentScan,
    ) -> None:
        """Record and log WHICH carve-out ③ conditions closed this guard-(i) redirect.

        ``scan`` is the G1 scan ``_route`` already made for the verdict (one scan per route).

        Bohr msg-7202 §2 (b) / msg-7204 B1 (endorsed by Einstein): the decision has already been
        made by :func:`~spirrow_mindwire.routing.guard_proposer_to_implementer`, short-circuiting
        as before; this is the diagnosis only. Every offline condition is evaluated (no network),
        so one notice names all of them. G3 is added only when no offline condition closed — the
        Decider was then consulted and :meth:`_proceed_vetoed_for` left its reason; otherwise G3
        was not evaluated and the notice says so. Logged at INFO as ``guard_i_redirect`` so the
        conductor log says more than ``conductor stopped: reason=human`` (the msg-881 blind spot).
        """
        head = messages[-1]
        head_id = _msg_id(head)
        closures = diagnose_carve_out_iii(
            head_msg_id=head_id,
            author_is_naysayer=author_role is self._naysayer_role,
            control_state_is_run=self._control_state is ControlState.RUN,
            message_is_attested=lambda: self._attested(head),
            open_tier_c_declarations=lambda: scan.open_declarations,
            naysayer_declared_no_tier_c=lambda: declares_no_tier_c(_content(head)),
        )
        if not closures:
            if self._g3_close_reason == "prefetch-missing":
                closures = (GuardIClosure(GuardICondition.G3_PREFETCH_MISSING, (head_id,)),)
            elif self._g3_close_reason is not None:
                closures = (GuardIClosure(GuardICondition.G3_VETO, (head_id,)),)
            else:
                logger.error(
                    "guard_i_redirect head=%s: no closed condition found — routing and diagnosis "
                    "disagree",
                    head_id,
                )
        self._guard_i_closures = closures
        self._guard_i_scan = scan
        logger.info(
            "guard_i_redirect head=%s author=%s closed_by=%s evidence=%s g1_boundary=%s "
            "g1_unmatched=%s g1_malformed=%s g1_ignored_non_recorder=%s "
            "g1_recorder_holds_loop_role=%s",
            head_id,
            author,
            ",".join(c.condition.value for c in closures) or "unknown",
            ";".join(f"{c.condition.value}:{'/'.join(c.evidence_ids)}" for c in closures) or "-",
            scan.boundary_msg_id or "-",
            ",".join(scan.unmatched) or "-",
            ",".join(scan.malformed) or "-",
            ",".join(scan.ignored_non_recorder) or "-",
            ",".join(f"{m}:{a}={r}" for m, a, r in scan.recorder_holds_loop_role) or "-",
        )

    def _g3_stop_inputs(self, origin_msg_id: str | None) -> tuple[bool, G3Result | None]:
        """``(g3_on_path, result)`` for the R-stop ``g3`` field of a stop on ``origin_msg_id``.

        ``g3_on_path`` comes from the target test ``_prefetch_proceed_veto`` itself ran for this
        head (Obj-20-2), not from a second copy of it. ``result`` is ``_proceed_veto`` and
        ``_g3_close_reason`` taken together (Obj-20-1); the close reason is copied only when
        :meth:`_proceed_vetoed_for` set it for that same head since the last prefetch, and is
        ``None`` otherwise (e.g. a stop between prefetch and ``_route``). ``matched_rule`` is the
        Decider result's field from :func:`run_proceed_veto_detail` for that same head
        (msg-13890 §2).
        (``tests/test_conductor_core.py::test_g3_stop_inputs_after_prefetch`` /
        ``::test_g3_stop_inputs_without_prefetch_is_off_path`` /
        ``::test_g3_stop_inputs_veto_reason_does_not_leak_to_the_next_head``.)
        """
        from ..secretary_shadow.stop_ledger import G3Result

        if not self._g3_prefetched_this_round:
            return False, None
        on_path = bool(origin_msg_id) and self._g3_on_path_head == origin_msg_id
        cached = self._proceed_veto
        if cached is None:
            return on_path, None
        head_id, vetoed, ask_score = cached
        return on_path, G3Result(
            head_msg_id=head_id,
            vetoed=vetoed,
            ask_score=ask_score,
            close_reason=self._g3_close_reason if self._g3_close_head == head_id else None,
            matched_rule=(
                self._g3_matched_rule[1]
                if self._g3_matched_rule is not None and self._g3_matched_rule[0] == head_id
                else None
            ),
        )

    def _g3_vetoed_by_decider(self, head_msg_id: str) -> bool:
        """True only when the Decider was consulted for exactly this head and vetoed it (G3).

        ``prefetch-missing`` (the Decider was never shown this head) is not an evaluated go and
        returns False, so that stop keeps its HUMAN reason (D5, msg-13034 §3). Pinned by
        tests/test_conductor_core.py::test_g3_veto_redirect_stops_on_go_gate and
        ::test_guard_i_redirect_without_decider_keeps_human_reason.
        """
        cached = self._proceed_veto
        return bool(
            head_msg_id
            and cached is not None
            and cached[0] == head_msg_id
            and cached[1]
            and self._g3_close_head == head_msg_id
        )

    def _proceed_vetoed_for(self, head_msg_id: str) -> bool:
        """G3 read-back (veto form), three states (Bohr msg-5229 R3', Einstein msg-5230):

        * entry for exactly this head, ``vetoed=False`` → not vetoed (the Decider was consulted —
          or is off — and did not say "ask the human"; G1 / G2 decide);
        * entry for exactly this head, ``vetoed=True`` → vetoed (Jev judged it a human matter);
        * no entry, an entry for another head, or an empty head id → vetoed, with an error log:
          the conductor cannot show the Decider was consulted for this head, which is an internal
          fault and must not be read as the Decider's "no veto".
        """
        cached = self._proceed_veto
        if not head_msg_id or cached is None or cached[0] != head_msg_id:
            logger.error("G3 prefetch missing for head=%s; carve-out ③ closed", head_msg_id)
            self._g3_close_reason = "prefetch-missing"
            self._g3_close_head = head_msg_id or None
            return True
        _, vetoed, ask_score = cached
        if vetoed:
            score = "?" if ask_score is None else f"{ask_score:.2f}"
            self._g3_close_reason = f"veto:{score}"
            self._g3_close_head = head_msg_id
        return vetoed

    async def _prefetch_proceed_veto(
        self, handoff: Handoff, messages: list[dict[str, Any]], round_index: int
    ) -> None:
        """D-4' G3 (veto form): ask the Decider whether this naysayer proceed must go to the human.

        Runs only for a ``ROLE`` handoff to the implementer whose author is not the human and for
        which :func:`~spirrow_mindwire.routing.carve_out_iii_admissible` — the very rule
        ``_route``'s guard applies before its own ``decider_vetoes`` thunk — already holds. Every
        consult writes an entry against the head's msg id, whatever the answer (``backend=off``,
        an error, grey-zone and ``LIKELY_NOT`` all write ``vetoed=False``); ``_route`` reads it
        back via :meth:`_proceed_vetoed_for`, where a missing entry closes the door (R3').
        """
        self._proceed_veto = None
        self._g3_matched_rule = None
        self._g3_on_path_head = None
        self._g3_close_head = None
        self._g3_prefetched_this_round = True
        if not messages or handoff.kind is not HandoffKind.ROLE:
            return
        if handoff.role is not self._implementer_role:
            return
        head = messages[-1]
        author = _author(head)
        if self._is_human(author):
            return
        if not carve_out_iii_admissible(
            author_is_naysayer=self._roster_role(author) is self._naysayer_role,
            control_state_is_run=self._control_state is ControlState.RUN,
            message_is_attested=lambda: self._attested(head),
            segment_declares_tier_c=lambda: self._segment_declares_tier_c(messages),
            naysayer_declared_no_tier_c=lambda: declares_no_tier_c(_content(head)),
        ):
            return
        self._g3_on_path_head = _msg_id(head) or None
        vetoed, ask_score, matched_rule = await run_proceed_veto_detail(
            self._decider,
            thread_id=self._thread_ref.thread_id,
            round_index=round_index,
            roster=self._roster,
            messages=[
                ThreadMessage(
                    msg_id=_msg_id(m),
                    author=_author(m),
                    content=_content(m),
                    parsed_next=parse_next_token(_content(m)),
                )
                for m in messages
            ],
        )
        head_id = _msg_id(head)
        if vetoed:
            logger.info(
                "conductor carve-out ③ vetoed by the Decider (G3): head=%s ask_score=%s",
                head_id,
                ask_score,
            )
        if not head_id:
            # No key to cache under; ``_proceed_vetoed_for`` will close (and log an error).
            logger.warning("G3 prefetch has no head msg id; carve-out ③ will close")
            return
        self._proceed_veto = (head_id, vetoed, ask_score)
        self._g3_matched_rule = (head_id, matched_rule)

    def _hold_recheck(
        self,
        gate: TierCGate,
        author: str,
        latest: dict[str, Any],
        decision: AdmissionDecision,
        decider_result: DecisionResult | None,
        holds: list[SecurityHold],
    ) -> AdmissionDecision | None:
        """Decide an ``RH-recheck`` head against each open hold (Bohr msg-9886 §2 / §3).

        Returns the recorded bounce, or ``None`` when the head is delivered. **Fail-closed**: the
        head is delivered only when the Decider runs in ``bounce`` mode, its result answers every
        open hold (and ``unheld_unbased``) per hold id, every hold is answered ``supplemented``,
        and the overall verdict is not ``LIKELY_NOT``. Otherwise it bounces:

        * no hold read, no decider, a mode other than ``bounce``, no / malformed result, or an
          answer missing for any hold → ``security-hold-no-verdict`` (re-sendable, nothing
          delivered or released);
        * any hold answered other than ``supplemented`` (``unsupplemented`` or ``unrelated``),
          ``unheld_unbased`` answered ``yes`` (even with every hold supplemented), or an
          actionable ``LIKELY_NOT`` → ``security-hold`` for the whole handoff.

        On delivery the supplemented holds are released by the ``ESCALATED`` row itself, through
        its ``holds_released`` stamp — the same replay path as a human's release (msg-9886 §3). If
        that write fails the holds stay (msg-9779). A bounce releases nothing; it appends history
        to every hold it touched and, when Jev says the head carries another unbased request,
        opens a hold on it (msg-9663 §1.1⁶ (b)).
        """
        bounce_mode = self._decider is not None and self._decider.tierc_mode == "bounce"
        raw = decider_result.raw_answers if decider_result is not None else None
        answers = read_hold_answers(holds, raw if bounce_mode else None)
        av = decider_result.actionable_verdict if decider_result is not None else None
        likely_not = isinstance(av, TierCV2Verdict) and av.kind is TierCVerdictKind.LIKELY_NOT
        if not holds or not answers.complete:
            reason, hint = BounceReason.SECURITY_HOLD_NO_VERDICT, SECURITY_HOLD_NO_VERDICT_HINT
        elif not answers.all_supplemented or likely_not or answers.unheld_unbased == UNHELD_YES:
            # A head that supplements every hold but also carries another unbased security
            # request is not delivered: it bounces whole and opens a hold on the new request
            # (PR #599 gate round 1).
            reason, hint = BounceReason.SECURITY_HOLD, SECURITY_HOLD_HINT
        else:
            self._write_escalated(gate, author, latest, decision, answers.supplemented_ids)
            return None
        complete = bool(holds) and answers.complete
        return gate.hold_bounce(
            author=author,
            label=decision.normalized_label,
            reason=reason,
            hint=hint,
            thread=self._thread_ref.thread_id,
            msg_id=_msg_id(latest),
            now=datetime.now(UTC),
            body=_content(latest),
            history=answers.history(reason.value) if complete else [],
            open_new=complete and answers.unheld_unbased == UNHELD_YES,
        )

    def _write_escalated(
        self,
        gate: TierCGate,
        author: str,
        latest: dict[str, Any],
        decision: AdmissionDecision,
        released: list[str],
    ) -> None:
        """Write ``ESCALATED`` for a delivered head. A failed write is logged and the head still
        reaches the human; the holds it would have released stay open (msg-9779)."""
        try:
            gate.escalated(
                author=author,
                decision=decision,
                thread=self._thread_ref.thread_id,
                msg_id=_msg_id(latest),
                now=datetime.now(UTC),
                holds_released=released,
            )
        except Exception:
            logger.warning(
                "tierc_gate ESCALATED row for msg=%s not written; its holds stay open",
                _msg_id(latest),
                exc_info=True,
            )

    def _open_security_holds(self, messages: list[dict[str, Any]]) -> list[SecurityHold]:
        """The head author's open security holds in this thread, or ``[]`` with the gate off.

        A read failure is logged and reads as no holds here; :meth:`TierCGate.admit` reads the
        same log and its own failure takes the gate's existing fail-open path (condition 2)."""
        if self._tierc_gate is None or not messages:
            return []
        try:
            return self._tierc_gate.holds(
                thread=self._thread_ref.thread_id,
                author=_author(messages[-1]),
                released_holds=self._hold_release_ids(messages),
            )
        except Exception:
            logger.warning("security holds not readable; asking without them", exc_info=True)
            return []

    def _hold_release_ids(self, messages: list[dict[str, Any]]) -> list[str]:
        """The hold ids a human released in this thread with ``HOLD-RELEASE: <id>`` (msg-9655
        §1.1''). Only a human identity's line counts; an agent cannot release its own hold."""
        released: list[str] = []
        for msg in messages:
            if self._is_human(_author(msg)):
                released.extend(hold_release_ids(_content(msg)))
        return released

    def _is_human(self, author: str) -> bool:
        """Is ``author`` the human (Tier-C) identity? Case-insensitive; empty identity ⇒ never (a
        fail-safe default that makes every design→implement handoff hard-reject).

        Author trust is the **environment** trust model (PR-2b-3 D-3): the chatroom accepts any
        ``author`` string, so this carve-out is best-effort loop-level noise-reduction, NOT the
        authoritative Tier-C guard — that is the human's manual ``main`` merge (mirrors the
        implementer allow-list's environment-containment stance). Stronger author authentication
        (ADR-11 normalization) is a deferred hardening. The rule itself lives in
        :func:`~.human_identity.is_human_identity`, shared with the shadow exporter (2d-14)."""
        return is_human_identity(author, self._human_identity)

    def _attested(self, msg: dict[str, Any]) -> bool:
        """Does ``msg`` carry a well-formed harness attestation stamp (P-3, Tier-C msg-970)?

        Since P-2 the naysayer adapter cannot spawn without a preflight that reads the gateway's
        own accounting row back, and the dispatcher stamps the resulting
        :class:`~spirrow_mindwire.value_objects.AttestationRecord` onto the posted body as the
        ``attest:`` line. So a naysayer post WITHOUT that line was not produced by an attested
        session — the thing the loop's carve-outs are named after ("the *independent* naysayer")
        was never shown to be independent for that post.

        ``backend`` within ``expected`` (:func:`~spirrow_mindwire.source_marker.attestation_agrees`:
        equality for a single backend, subset for the codex tier's ``codex|gemini-fallback``,
        ADR-14 §7.6) is required as well as well-formedness, and what that buys is
        narrow enough to be worth stating exactly. It refuses a stamp whose own fields RECORD a
        mismatch — an observation that the tier resolved somewhere other than the independent
        distribution. P-2 fails closed before such a record is ever rendered, so the harness does
        not emit one today; the check is therefore defence in depth against a later change that
        stamped a mismatch "informationally" instead of refusing, plus a hand-written line that
        names some other backend.

        It buys **no replay protection**, and an earlier version of this docstring wrongly said it
        did (naysayer objection, ``T-pr-review-144`` msg-973 §1 — correct, and this is the
        correction). A stamp copied verbatim out of another thread, another session, or a
        months-old post satisfies the comparison, because ``backend`` and ``expected`` travel
        *inside* the copied line and still agree there. Nothing in the marker binds it to the
        message it sits on — no thread id, no message id, no signature — so nothing here can tell a
        replay from an original. ``test_carve_out_three_cannot_detect_a_replayed_stamp`` drives
        exactly that case through the carve-out to the implementer and passes.

        ★ **This is noise-reduction, not authentication, and the difference is not a caveat — it is
        the accurate description of what this can do.** The input is a chatroom body, and the
        chatroom accepts any ``author`` string with any text in it, so a stamp is forgeable by
        anyone who can post: exactly the trust model :meth:`_is_human` already states for author
        names. What the check buys is that the ordinary way to be un-attested — a naysayer turn
        that ran without a preflight, or a post from outside the harness — stops being
        indistinguishable from an attested one. It does not make a forged gate impossible, and
        nothing downstream should be written as though it did; the authoritative Tier-C guard
        remains the human's manual ``main`` merge.

        Only the LAST non-empty line is examined, because that is precisely where
        :func:`~spirrow_mindwire.source_marker.append_markers` puts the stamp — after the body,
        always last. Scanning the whole body would count a critique that merely *quotes* a marker
        (this arc's own review turns did exactly that) as a stamp. Note this reads a persisted
        chatroom message; msg-834 §2 (b) — "the harness never parses an agent body to *build* a
        marker" — is a constraint on the write path and is untouched.
        """
        record = parse_attestation_marker(_content(msg))
        return record is not None and attestation_agrees(record)

    def _naysayer_consulted(self, messages: list[dict[str, Any]]) -> bool:
        """Has an ATTESTED naysayer posted since the last ``NEXT: human`` boundary (excl. latest)?

        The "current segment" is the run of messages after the most recent prior human handoff (or
        the thread start). A naysayer-authored message anywhere in it means this design has already
        had its independent review, so a fresh ``NEXT: human`` may proceed to the human — preventing
        an endless re-review of every disposition while still guaranteeing at least one consult.

        P-3a (Tier-C msg-954 §2 / msg-970): "naysayer-authored" is no longer sufficient — the post
        must also carry the harness's attestation stamp (:meth:`_attested`). Authorship alone said
        nothing about whether the reviewer was the independent distribution; the whole point of Obj2
        is that the consult be independent, so the marker of independence is what has to be present.

        An un-attested naysayer post therefore does not discharge the obligation and the human
        terminal forces one consult — the pre-existing Obj2 path, not a new one. The cost is bounded
        at **one** extra consult per segment: the forced turn runs through the adapter, which cannot
        spawn without attesting, so its reply carries the stamp and every later check in the segment
        is satisfied. (And a forced consult never re-fires on the naysayer's own latest message, so
        the two cannot ping-pong.)
        """
        segment = messages[:-1]  # exclude the latest msg (the one now handing to human)
        bounced = _bounced_msg_ids(messages)
        boundary = 0
        for i, msg in enumerate(segment):
            # Layer 3: a past message that ended a segment with ``next_participant: human`` (with
            # or without a matching body NEXT: line) is a segment boundary just as a body ``NEXT:
            # human`` is. Passing the field here keeps the boundary rule symmetric with the
            # latest-message routing above — both sides read the same field via the same resolver
            # (Bohr msg-179 §3-2).
            past = resolve_handoff(
                _content(msg),
                self._roster,
                next_participant=_next_participant(msg),
                posted_at=posted_at_of(msg),
            )
            # 2e-1b: a ``NEXT: human`` the admission gate bounced never reached the human, so it
            # does not end the segment — else the author's RETRY / relabelled reply would force a
            # second consult of a design the naysayer already reviewed. Matched by the msg_id
            # the notice names, not by adjacency: another post can land in between (#398 advisory).
            if past.kind is HandoffKind.HUMAN and _msg_id(msg) not in bounced:
                boundary = i + 1
        return any(
            self._roster_role(_author(msg)) is self._naysayer_role and self._attested(msg)
            for msg in segment[boundary:]
        )

    def _roster_role(self, author: str) -> Role | None:
        """Resolve a message author (persona name) to its role, case-insensitively."""
        return roster_role(self._roster, author)

    async def _fetch_messages(self) -> list[dict[str, Any]]:
        # T-error-envelope-read-as-data (msg-1115 §2): a refused read used to
        # come back as an error envelope inside a nominally-successful response,
        # ``result.get("messages", [])`` yielded ``[]``, ``run`` saw an empty
        # thread and stopped on :attr:`StopReason.EMPTY` with no trace of the
        # refusal. The client now elevates the envelope to
        # :class:`MagickitMcpError` (parse_tool_result), so a refusal surfaces
        # as an exception at ``call_tool`` and cannot be mistaken for "no
        # messages yet". The ``isinstance(result, dict)`` defence below is kept
        # for a *different* class of bug (a well-formed but oddly-shaped
        # response); the envelope path used to hide inside it and no longer
        # does.
        with enter_phase(self._run_phase, "thread.read"):
            result = await self._mcp.call_tool(
                "chatroom_get_thread",
                {
                    "project": self._thread_ref.project_id,
                    "thread_id": self._thread_ref.thread_id,
                    "mode": "full",
                },
            )
        messages = result.get("messages", []) if isinstance(result, dict) else []
        self._thread_tags = _thread_tags(result)
        self._thread_owner = _thread_owner(result)
        # W-2 (T-role-sessions-cannot-post-to-related-threads v0.10): a stored relay report never
        # takes part in progress, so the head handoff stays the one before it. Independent of any
        # current relay setting (tests/test_relay_core.py::test_is_relay_independent_of_settings).
        return drop_relay_messages([m for m in messages if isinstance(m, dict)])

    async def _fire_pr_gate(self, pr_ref: str) -> tuple[RelayRoute, dict[str, Any]]:
        """Fire the Tier B naysayer review on ``pr_ref`` and take back its verdict (PR-2b-2).

        Synchronous (ADR-19 N-1): the orchestrator runs the CI-gate + Gemini judge + GitHub
        submit, posts its critique to the ``T-pr-review-<repo>-<n>`` ledger and relays the
        verdict (with the critique body, so the implementer has its fix context) into the design
        thread named here. The relay used to live in this class, which made the destination a
        property of the *caller*: a hand-run driver held no design thread and silently relayed
        nothing. Returns the relay route (U3', decided once by the relay writer) and the relay
        **message**, so the implementer is dispatched on that relay event and sees the critique,
        not its own trigger (Tier B msg-567 #1).
        """
        assert self._orchestrator is not None
        turn = (
            self._run_phase.begin_turn(
                round_index=self._run_phase.rounds_started - 1,
                role="pr_gate",
                identity=pr_ref,
                phase=PHASE_PR_GATE,
            )
            if self._run_phase is not None
            else None
        )
        with enter_phase(self._run_phase, PHASE_PR_GATE):
            try:
                _thread_ref, _outcome, relay_msg = await self._orchestrator.fire_pr_review(
                    project=self._thread_ref.project_id,
                    pr_ref=pr_ref,
                    design_thread=self._thread_ref.thread_id,
                    implementer=self._implementer_identity,
                )
            except NaysayerBackendHeld as held:
                # D-2: the gate's pass 1 met a transient Lexora hold before any post/submit.
                if self._stop_slot is not None:
                    self._stop_slot.naysayer_held = held
                raise
        if turn is not None and self._run_phase is not None:
            self._run_phase.end_turn(turn)
        # The route the relay writer decided (U3'). A relay dict without one — a caller that
        # predates U3', or a malformed return — fails to the human, the safe direction.
        route = relay_msg.get("route") if isinstance(relay_msg, dict) else None
        if not isinstance(route, RelayRoute):
            route = RelayRoute.HUMAN
        return route, relay_msg

    async def _post_as_relay(self, body: str, *, author: str = RELAY_AUTHOR) -> dict[str, Any]:
        """Post ``body`` into the design thread under the reserved relay author.

        ``author`` is :data:`RELAY_AUTHOR` for every gate record. The one other value is
        :data:`~spirrow_mindwire.pr_event_advance.decide.PR_EVENT_RELAY_AUTHOR`, for the
        settled-PR post (:meth:`_post_if_pr_settled`): that post is not a gate record, so it
        stays out of the ``verdict_heads`` / ``ci_route_heads`` readers that narrow to the relay
        author.

        Shared by the two conductor-authored PR-gate posts — the R3/R5 admission escalation and
        the R4 ci-route dispatch — because they need identical handling of the one failure that
        is not an error: a design thread resolved out from under an in-flight gate (W3). Writing
        that handling once is what keeps the two from drifting into two different answers to the
        same question. The verdict relay is a third writer under the same author, but it lives
        in :meth:`~spirrow_mindwire.orchestrator.PrReviewOrchestrator._post_design_relay` —
        "posting the verdict" is part of *firing* the gate, not of the conductor's own
        record-keeping (T-pr-gate-relay-belongs-to-the-conductor D-1: no destination, no fire).
        The single-definition author name shared with that writer is
        :data:`~spirrow_mindwire.conductor.gate_records.RELAY_AUTHOR`.
        """
        try:
            result = await self._mcp.call_tool(
                "chatroom_post_message",
                {
                    "project": self._thread_ref.project_id,
                    "thread_id": self._thread_ref.thread_id,
                    "msg_type": "report",
                    "author": author,
                    "content": body,
                    # No ``role`` here, deliberately (D-1 sweep, T-dispatched-turn).
                    # The other two harness write paths now supply one; this relay does
                    # not, because it holds no role. It is the conductor restating a
                    # verdict the Tier B driver produced elsewhere, and the honest value
                    # for "which role authored this" is none. Claiming ``naysayer``
                    # because the content came from one would put a role stamp on a post
                    # no reviewer wrote — manufacturing exactly the evidence the I-6
                    # invariant exists to make meaningful.
                },
            )
        except ThreadResolvedError as exc:
            # W3 (T-sweeper-posts-into-resolved-thread-blocks-r2-deploy Bohr
            # msg-536): the design thread is resolved. This is the same
            # async-verdict race Einstein msg-531 Objection 2 named,
            # measured from the receiving side: a human resolved the design
            # thread while the PR-gate was still computing, and the relay
            # has nowhere to land as a chatroom record. The admission
            # escalation / ci-route posts are the conductor's own
            # observations of CI — a human summoned by R3 or R5 needs the
            # reason on a durable surface; the R4 marker exists to key R5
            # on the next tick. Of OBL-CHATROOM-PRODUCER-READER-SURFACE's
            # three allowed surfaces this is **disposition (3)**: fail
            # loudly (log warning) and return a stub so the caller reads
            # the empty ``msg_id`` as "the record did not land". Non-
            # retryable (msg-536 W5), terminal for this thread; the
            # refusal is never itself posted into a chatroom thread
            # (msg-534 W4a). Duplicating this handling here — instead of
            # sharing one helper with ``_post_design_relay`` — is the
            # accepted cost of the split: two files' worth of "handle a
            # dropped relay" is a Principle-2 hybrid, but merging them
            # would put the writer of the *verdict* back in this module,
            # which is exactly what T-pr-gate-relay-belongs-to-the-
            # conductor's D-1 rules out (msg-2836 §advisory objection).
            logger.warning(
                "pr-gate design-thread relay dropped (thread %r resolved): %s. "
                "GitHub PR review is the primary artifact and still stands; "
                "no retry — refusal is terminal for this thread.",
                self._thread_ref.thread_id,
                exc,
            )
            return {
                "msg_id": "",
                "author": author,
                "content": body,
            }
        msg = result.get("msg") if isinstance(result, dict) else None
        msg_id = str(msg.get("msg_id") or "") if isinstance(msg, dict) else ""
        self._note_round_post(msg_id)
        return {
            "msg_id": msg_id,
            "author": author,
            "content": body,
        }

    async def _pr_gate_stop(
        self,
        rounds: int,
        reason: StopReason,
        last_msg_id: str | None,
        forced: int,
        forced_saveable: int,
        *,
        detail: str,
        pr_token: str | None,
        why: str,
    ) -> ConductorOutcome:
        """The one exit of every PR-gate stop that may end on the human (msg-13237 Obj-18-1 cut).

        ``detail`` is the human detail the site would carry. When the final reason is not
        :attr:`StopReason.HUMAN` (``SETTLED`` in a receiving thread, ``MERGE_WAIT``) it is dropped
        and nothing is posted. When the stop is HUMAN with ``pr_gate_unrouted`` — nothing this
        tick confirmably explains the stop; NOTICE_POLICY maps it to NEW_NOTICE — the notice is
        posted here, once, and becomes the last msg.
        A notice that comes back without a msg_id writes the stop line with
        ``relay_post_failed=1`` and raises :class:`RelayPostFailedError` (non-zero exit, the
        StandDownError precedent of msg-11624 D3). Pinned by ``tests/test_conductor_core.py::
        test_failed_admission_escalation_posts_one_unrouted_notice``,
        ``::test_failed_escalation_and_failed_notice_exit_nonzero_with_relay_post_failed``,
        ``::test_merge_wait_gate_stop_posts_no_unrouted_notice`` and
        ``tests/test_gate_request_receiving.py::test_receiving_thread_verdict_dispatches_nobody_and_settles``.
        """
        from .stop_detail import NOTICE_POLICY, NoticePolicy, StopDetail

        human_detail = _human_detail(reason, detail)
        if (
            human_detail is None
            or NOTICE_POLICY.get(StopDetail(human_detail)) is not NoticePolicy.NEW_NOTICE
        ):
            return self._stop(
                rounds, reason, last_msg_id, forced, forced_saveable, detail=human_detail
            )
        notice_id = await self._post_pr_gate_unrouted_notice(pr_token, why)
        if not notice_id:
            self._stop(
                rounds,
                reason,
                last_msg_id,
                forced,
                forced_saveable,
                detail=human_detail,
                relay_post_failed=True,
            )
            raise RelayPostFailedError(detail=human_detail)
        return self._stop(rounds, reason, notice_id, forced, forced_saveable, detail=human_detail)

    async def _new_notice_stop(
        self,
        rounds: int,
        reason: StopReason,
        head: dict[str, Any],
        forced: int,
        forced_saveable: int,
        *,
        why: str,
        last_msg_id: str | None = None,
    ) -> ConductorOutcome:
        """NEW_NOTICE stop for ``dispatched_silent`` / ``round_cap`` (msg-11626 D3, D2).

        When the head the run stops on is still a ROLE handoff, nobody would act on it and
        head_skip would not SKIP it, so a ``conductor-relay`` notice ending in ``NEXT: human`` is
        posted and becomes the stop's last msg. Any other head explains the stop itself and
        nothing is posted. A notice without a msg_id writes ``relay_post_failed=1`` and raises
        :class:`RelayPostFailedError`. Pinned by tests/test_conductor_core.py::
        test_dispatched_silent_posts_one_new_notice, ::test_round_cap_posts_one_new_notice and
        ::test_dispatched_silent_notice_without_msg_id_exits_with_relay_post_failed.

        Producer declaration (OBL-CHATROOM-PRODUCER-READER-SURFACE):

        - Intended reader: the human who owns the thread (the ROLE handoff was not carried out
          and the run cannot retry it safely), and head_skip on the next tick, which SKIPs the
          final ``NEXT: human``.
        - Fallback when the thread is gone: :meth:`_post_as_conductor_relay` turns a
          :class:`ThreadResolvedError` into an empty msg_id, and this method then writes the stop
          line with ``relay_post_failed=1`` and raises :class:`RelayPostFailedError`
          (disposition (3), fail loudly; pinned by ::test_dispatched_silent_notice_without_msg_id_
          exits_with_relay_post_failed).
        """
        from .handoff import resolve_handoff

        head_id = _msg_id(head)
        # The stop's last msg when nothing is posted: the head itself, unless the caller names
        # the msg the run last processed (ROUND_CAP keeps its pre-notice ``processed_msg_id``).
        prior = head_id if last_msg_id is None else last_msg_id
        if resolve_handoff(_content(head), self._roster).kind is not HandoffKind.ROLE:
            return self._stop(rounds, reason, prior, forced, forced_saveable)
        body = (
            f"Conductor stop — {reason.value}\n\n"
            f"{head_id} の handoff を受けましたが、{why}ため、この run は止まりました。"
            "この run ではこれ以上 role を起動しません。\n\n"
            "NEXT: human"
        )
        notice_id = _msg_id(await self._post_as_conductor_relay(body))
        if not notice_id:
            logger.error(
                "%s notice returned no msg_id (publication unconfirmed); stop keeps prior head",
                reason.value,
            )
            self._stop(rounds, reason, prior, forced, forced_saveable, relay_post_failed=True)
            raise RelayPostFailedError(detail=reason.value)
        return self._stop(rounds, reason, notice_id, forced, forced_saveable)

    async def _post_pr_gate_unrouted_notice(self, pr_token: str | None, why: str) -> str:
        """Post the NEW_NOTICE for a PR-gate stop with no confirmed explanation (msg-13200).

        "No confirmed explanation" means no post this tick whose msg_id came back explaining the
        failed handoff: the gate may have fired, and an earlier post (e.g. the CI-route post with
        no implementer, or a post whose response lacked a msg_id) may stand in the thread.

        The ``pr_gate_unrouted`` detail (msg-13200 / msg-13209): without this post the head stays
        the implementer's ``NEXT: pr-review ...`` and the stop is visible only as a
        ``conductor.stop_record`` event. Pinned by
        ``tests/test_conductor_core.py::test_pr_review_without_orchestrator_posts_unrouted_notice``
        and ``::test_pr_review_with_unparseable_ref_posts_unrouted_notice``.

        Returns the posted notice's msg_id, or ``""`` when the post came back without one.

        Producer declaration (OBL-CHATROOM-PRODUCER-READER-SURFACE):

        - Intended reader: the human who owns the thread — the conductor could not safely continue
          the PR-gate handoff, so a person has to pick it up — and head_skip on the next tick,
          which SKIPs the final ``NEXT: human``.
        - Fallback when the thread is gone: :meth:`_post_as_conductor_relay` turns a
          :class:`ThreadResolvedError` into an empty msg_id, and :meth:`_pr_gate_stop` then writes
          the stop line with ``relay_post_failed=1`` and raises :class:`RelayPostFailedError`
          (disposition (3), fail loudly; pinned by ``tests/test_conductor_core.py::
          test_w3_pr_gate_relay_thread_resolved_does_not_crash_and_routes_to_human`` and
          ``::test_failed_escalation_and_failed_notice_exit_nonzero_with_relay_post_failed``).
        """
        ref = f"`{pr_token}`" if pr_token else "(PR ref なし)"
        body = (
            "Conductor stop — PR-gate unrouted\n\n"
            f"`NEXT: pr-review` を受けましたが、{why}。対象: {ref}。\n\n"
            "NEXT: human"
        )
        result = await self._post_as_conductor_relay(body)
        msg_id = _msg_id(result)
        if not msg_id:
            logger.error(
                "pr_gate_unrouted notice returned no msg_id (publication unconfirmed); "
                "stop keeps prior head"
            )
        return msg_id

    async def _post_as_conductor_relay(self, body: str) -> dict[str, Any]:
        """Post ``body`` into the design thread under :data:`CONDUCTOR_RELAY_AUTHOR`.

        The T-human-terminal-overuse D-1 write-back (Bohr msg-2540 approved by Einstein msg-2539).
        Same shape and same fail-loud-on-resolved-thread disposition as :meth:`_post_as_relay`, but
        under a distinct reserved author — deliberately. The two writers do different jobs and are
        keyed on by different readers:

        - ``pr-gate-relay`` — PR-gate verdict / R3+R5 admission / R4 ci-route.
          Read by :func:`~.gate_records.verdict_heads` (R6 dedupe) and
          :func:`~.gate_records.ci_route_heads` (R5 second-red input). Those readers narrow to
          this author for noise rejection (module docstring, "the two readers are deliberately
          restricted to messages authored by the conductor's relay author").
        - ``conductor-relay`` — the D-1 redirect write-back. Nothing reads this author for
          decision-making yet; the D-1 mechanism only requires that head_skip see a moved head
          (which any author with a stop-token ``NEXT:`` line would do). Isolating it from the
          PR-gate readers is what msg-2539 Objection 1 named as necessary.

        Fail-safe on :class:`~spirrow_mindwire.magickit.client.ThreadResolvedError`: the design
        thread was resolved out from under this write. Same disposition as ``_post_as_relay`` —
        log a warning and return a stub with an empty msg_id; the D-1 write-back is transitional
        (no reader keyed on it), so losing one is not silent gap-creation the way losing a
        verdict relay would be.
        """
        try:
            result = await self._mcp.call_tool(
                "chatroom_post_message",
                {
                    "project": self._thread_ref.project_id,
                    "thread_id": self._thread_ref.thread_id,
                    "msg_type": "report",
                    "author": CONDUCTOR_RELAY_AUTHOR,
                    "content": body,
                    # No ``role`` here, deliberately. Same reasoning as ``_post_as_relay`` and
                    # the ``pr-gate-relay`` yaml entry: the body is the conductor's own framing
                    # of the redirect it just performed, not any role's verbatim speech.
                    # Claiming a role would fabricate the very evidence the I-6 invariant exists
                    # to make meaningful (msg-2540 §1-4).
                },
            )
        except ThreadResolvedError as exc:
            logger.warning(
                "guard-(i) redirect write-back dropped (thread %r resolved): %s. "
                "No retry — refusal is terminal for this thread "
                "(OBL-CHATROOM-PRODUCER-READER-SURFACE disposition 3, fail loudly).",
                self._thread_ref.thread_id,
                exc,
            )
            return {
                "msg_id": "",
                "author": CONDUCTOR_RELAY_AUTHOR,
                "content": body,
            }
        msg = result.get("msg") if isinstance(result, dict) else None
        msg_id = str(msg.get("msg_id") or "") if isinstance(msg, dict) else ""
        self._note_round_post(msg_id)
        return {
            "msg_id": msg_id,
            "author": CONDUCTOR_RELAY_AUTHOR,
            "content": body,
        }

    def _render_guard_i_redirect_notice(
        self,
        handoff: Handoff,
        latest: dict[str, Any],
        messages: list[dict[str, Any]],
        stop_reason: StopReason,
    ) -> str | None:
        """The T-human-terminal-overuse D-1 write-back body, or ``None`` when not applicable.

        Fires only when the stop is a guard-(i) redirect: the handoff is a ROLE handoff to the
        implementer, and the stop reason is :attr:`StopReason.HUMAN` — an explicit ``NEXT: human``
        (``handoff.kind is HUMAN``) does not qualify (the author's own decision needs no
        write-back, and the head already carries a stop token so head_skip already handles it).

        The final ``NEXT:`` line's target is determined by :meth:`_guard_i_redirect_target`
        (msg-2540 §2-5 rule):

        - author is the implementer (self-nomination, msg-2537 §4's 3/5 stuck threads) or the
          author's role is unknown to the roster → ``NEXT: human`` (self-terminating: head_skip
          Stage 1 will SKIP this new head on the next tick, ending the bounce loop).
        - author is proposer / naysayer, first redirect this episode → ``NEXT: <author>``
          (author-directed autonomous correction: the author is dispatched on the next tick to
          read the notice and rewrite the routing itself, guard (i) does not re-fire because the
          relay author's role is not implementer).
        - author is proposer / naysayer, second redirect this episode (D-1c episode limit) →
          ``NEXT: human`` (bounded cost of the author-directed path).

        Quoted violation tokens (``NEXT: <implementer>`` shown as an example inside prose) are
        kept OUT of line-start position by wrapping them in backticks and preceding them with
        prose — :func:`~.handoff.parse_next_token` reads the LAST line-start ``NEXT:`` and the
        body has exactly one such line (the final ``NEXT: <target>`` at the bottom), so no
        quoted example can hijack the parse (msg-2540 §4 D-1b, test-pinned by
        ``test_guard_i_redirect_body_parse_is_hijack_safe``).
        """
        if stop_reason is not StopReason.HUMAN:
            return None
        if handoff.kind is not HandoffKind.ROLE or handoff.role is not self._implementer_role:
            return None
        author = _author(latest)
        author_role = self._roster_role(author)
        target = self._guard_i_redirect_target(author, author_role, messages)
        return self._format_guard_i_redirect_body(
            author=author,
            author_role=author_role,
            handoff=handoff,
            target=target,
            closures=self._guard_i_closures,
            scan=self._guard_i_scan,
        )

    def _guard_i_redirect_target(
        self,
        author: str,
        author_role: Role | None,
        messages: list[dict[str, Any]],
    ) -> str:
        """The final ``NEXT:`` target for a D-1 redirect write-back (msg-2540 §2-5).

        Implementer / unknown author → ``human``: self-terminating, bounces stop next tick
        (msg-2540 §2-2: an author-directed relay with role=None re-enters guard (i) and repeats).

        Proposer / naysayer author, first redirect this episode → ``<author>``: author-directed
        autonomous correction (msg-2540 §2-1: relay's own author has role=None so guard (i) does
        not fire on the relay's own turn; the AUTHOR is dispatched next and can read the notice).

        Second redirect in the same episode → ``human``: the D-1c bound (msg-2540 §2-4). Without
        it a stubborn author looping on the same mistake would spin the loop at 1 launch/tick,
        which is a strictly-worse regression than the free spin we replaced.
        """
        if author_role is None or author_role is self._implementer_role:
            return HUMAN_TOKEN
        if self._has_prior_guard_i_relay_in_episode(messages, author):
            return HUMAN_TOKEN
        return author

    def _has_prior_guard_i_relay_in_episode(
        self, messages: list[dict[str, Any]], current_author: str
    ) -> bool:
        """Is there already a D-1 relay in the current episode? (msg-2540 §2-4 candidate impl.)

        An "episode" is the run of turns bounded by turns routed WITHOUT a redirect. Walk back
        from the message BEFORE the head (``messages[-2]``); if we see a prior
        ``CONDUCTOR_RELAY_AUTHOR`` post before we cross an episode boundary (any author that is
        neither the current author nor this relay), a prior redirect happened this episode and
        the D-1c bound applies.

        The predicate is a pure function of the message list — no persisted state — so a test
        can drive it directly (``test_guard_i_second_redirect_in_episode_uses_human``).
        """
        for msg in reversed(messages[:-1]):
            msg_author = _author(msg)
            if msg_author == CONDUCTOR_RELAY_AUTHOR:
                # A Tier-C bounce notice (2e-1b) is a different write-back, not a D-1 redirect: it
                # ends the episode like any other non-author post rather than counting toward D-1c.
                return not is_bounce_notice(_content(msg))
            if msg_author != current_author:
                return False
        return False

    def _format_guard_i_redirect_body(
        self,
        *,
        author: str,
        author_role: Role | None,
        handoff: Handoff,
        target: str,
        closures: tuple[GuardIClosure, ...] | None = None,
        scan: SegmentScan | None = None,
    ) -> str:
        """Render the D-1 write-back body. See :meth:`_render_guard_i_redirect_notice` for shape.

        The body is one screen of prose (nothing computed at read time), so the whole notice is
        the author's ``NEXT:`` line + the redirect verdict + the routing that comes next. The
        final line is the ONLY line-start ``NEXT:`` line — every mention of ``NEXT: <role>``
        elsewhere is inside prose (preceded by Japanese text, then backticks around the token),
        because :func:`~.handoff.parse_next_token` takes the last line-start match and a quoted
        example that started a line would hijack the parse (msg-2540 §4 D-1b).
        """
        author_role_label = author_role.value if author_role is not None else "roster に未登録"
        implementer_token = handoff.identity or handoff.token or "<implementer>"
        # msg-2540 §2-5 explains the observed audience for each of the two possible targets. This
        # framing is written for the author who is being redirected (the one whose next event
        # will be the relay itself, if target is the author) OR for the human reader who opens
        # the thread when it has come to rest (if target is human). Both need to see the same
        # facts, so the body does not branch on target for the diagnostic prose.
        target_line = f"NEXT: {target}"
        closed_block = self._render_guard_i_closures(closures, scan)
        return (
            f"{GUARD_I_REDIRECT_TITLE} (design→implement Tier-C gate)\n\n"
            f"直近の post ({author}, role: {author_role_label}) の `NEXT:` は "
            f"implementer (`{implementer_token}`) を指しました。guard (i) はこの handoff を "
            "Tier-C の gate として拦截し、実装へは通しません "
            "(ADR-2026-06-03-17, T-human-terminal-overuse D-1)。\n\n"
            "carve-out の該当状況:\n"
            f"- ① human-authored Tier-C decide — 不適合: author (`{author}`) は human "
            "identity ではありません。\n"
            "- ② PR-gate verdict relay — 不適合: この handoff は PR-gate の verdict relay "
            "ではありません。\n"
            "- ③ attested independent naysayer proceed under control=`run` — 不適合。"
            "今回閉じた条件は次のとおりです (T-guard-i-latches-on-discharged-tierc-line):\n"
            f"{closed_block}\n"
            "実装へ進める経路は 2 つだけです — human が直接 `NEXT: <implementer>` を "
            "書く (carve-out ①)、あるいは attested naysayer が control=`run` 下で "
            "`NEXT: <implementer>` を書く (carve-out ③) — どちらも proposer が "
            "自己前進で implementer を指名する形は取れません "
            "(Einstein msg-601 Fix-1: *Only* the naysayer may advance to code)。\n\n"
            "この post は conductor 自身の書き戻しです (author: "
            f"`{CONDUCTOR_RELAY_AUTHOR}`、role: なし)。head_skip Stage 1 の SKIP token 集合 "
            "は closed set `{human, none}` — この relay の `NEXT:` が動くことで、"
            "同じ head が永続 relaunch されるループ (msg-2537 §4 実測 288 回) が終端します。\n\n"
            f"{target_line}"
        )

    def _render_guard_i_closures(
        self, closures: tuple[GuardIClosure, ...] | None, scan: SegmentScan | None
    ) -> str:
        """One bullet per CLOSED condition, each with its evidence msg id(s) and how to open it.

        Replaces the fixed "あるいは" list of every possible condition (msg-881, which named none of
        them; Bohr msg-7202 §2 (b) / msg-7204 B1). Every line starts with indentation and ``-``, so
        none can be read as a ``NEXT:`` / ``TIER-C:`` / ``TIER-C-RESOLVED:`` line by the parsers
        that read this relay back.
        """
        if not closures:
            return (
                "  - 閉じた条件を特定できませんでした "
                "(診断なし。conductor ログを確認してください)。\n"
            )
        lines: list[str] = []
        offline_closed = False
        for closure in closures:
            ids = ", ".join(i for i in closure.evidence_ids if i) or "(msg id なし)"
            cond = closure.condition
            if cond is GuardICondition.NOT_NAYSAYER:
                offline_closed = True
                lines.append(
                    f"  - naysayer ではない — {ids} の author は roster 上 naysayer ではありません "
                    "(③ を使えるのは attested naysayer の proceed だけです)。"
                )
            elif cond is GuardICondition.NOT_RUN:
                offline_closed = True
                lines.append(
                    f"  - control が `run` ではない — この project の loop control は "
                    f"`{self._control_state.value}` です。"
                )
            elif cond is GuardICondition.NOT_ATTESTED:
                offline_closed = True
                lines.append(
                    f"  - attest なし — {ids} の最終行に attest stamp が無いか、"
                    "`backend` と `expected` が一致しません。"
                )
            elif cond is GuardICondition.G1:
                offline_closed = True
                lines.append(self._render_g1_closure(ids, scan))
            elif cond is GuardICondition.G2:
                offline_closed = True
                lines.append(
                    f"  - G2 — {ids} の `NEXT:` 直上の行が `TIER-C-CHECK: none` ではありません "
                    "(空行がはさまっても閉じます)。"
                )
            elif cond is GuardICondition.G3_PREFETCH_MISSING:
                lines.append(
                    f"  - G3 — {ids}: G3 の事前取得が欠落しました (内部エラー。"
                    "Decider の判定ではありません)。"
                )
            elif cond is GuardICondition.G3_VETO:
                score = (self._g3_close_reason or "veto:?").removeprefix("veto:")
                lines.append(f"  - G3 — {ids}: Jev が人に聞くべきと判定 (p={score})。")
        if offline_closed:
            lines.append("  - G3 — 未評価 (前段の条件で閉じたため、Decider は呼んでいません)。")
        return "\n".join(lines) + "\n"

    def _render_g1_closure(self, ids: str, scan: SegmentScan | None) -> str:
        """The G1 bullet: every open declaration, the human boundary, and the discharge route."""
        boundary = (
            f"最後の human 投稿 {scan.boundary_msg_id} 以降"
            if scan is not None and scan.boundary_msg_id
            else "このスレッドに human の投稿は無く、全文が対象"
        )
        human = self._human_identity or "<human identity>"
        text = (
            f"  - G1 — 未解消の `TIER-C:` 宣言 {ids} ({boundary})。開け方: human が投稿する、"
            "または tier_c_recorders に登録された記録者が宣言 1 件につき 1 行 "
            f"`TIER-C-RESOLVED: <msg-id> decided-by={human} on=YYYY-MM-DD` を書く。"
        )
        if scan is not None:
            notes = []
            if scan.unmatched:
                notes.append(
                    f"対応する宣言が区間内に無い解消記録: {', '.join(scan.unmatched)} (unmatched)"
                )
            if scan.malformed:
                notes.append(f"書式に合わない解消記録を含む投稿: {', '.join(scan.malformed)}")
            if scan.ignored_non_recorder:
                notes.append(
                    "記録者でない author の解消記録 (無視): " + ", ".join(scan.ignored_non_recorder)
                )
            for msg_id, who, role in scan.recorder_holds_loop_role:
                notes.append(
                    f"{msg_id} の解消記録は無効: {who} は本スレッドで {role} "
                    "(recorder-holds-loop-role)"
                )
            if notes:
                text += " 参考: " + " / ".join(notes) + "。"
        return text

    async def _admit(
        self, pr: PrRef, latest: dict[str, Any], messages: list[dict[str, Any]]
    ) -> tuple[AdmissionResult, CheckRollup, datetime | None] | None:
        """Run pre-gate CI-wait admission for ``pr``, or ``None`` to keep the pre-wiring path.

        ``None`` is returned for exactly two situations, and they are deliberately given the
        same answer: no rollup source is wired at all, and a wired source that could not READ
        the rollup. Both mean "admission has nothing to judge on", and the only honest response
        to that is the behaviour that shipped before admission existed — fire the gate. Mapping
        an unread rollup onto ``rollup=[]`` instead would hand ``gate_admission`` a *measured*
        empty and let R1a / R1b rule on a fiction, which is precisely what that function's own
        parameter documentation forbids ("the caller must not conflate 'empty' with 'not yet
        fetched'").

        ``nomination_is_self`` — the one input this call site has to interpret rather than read
        ------------------------------------------------------------------------------------

        The parameter is documented as "``True`` if the latest ``NEXT: pr-review <ref>`` was
        authored by the conductor's own pr-gate-relay". Taken as a literal predicate at THIS
        call site it is a constant ``False``, and the measurement is one line: the writers that
        post under :data:`RELAY_AUTHOR` — the verdict relay in
        :meth:`~spirrow_mindwire.orchestrator.PrReviewOrchestrator._post_design_relay`,
        :meth:`_post_admission_escalation`, :meth:`_post_ci_route`, and the R6 note
        :meth:`_post_already_reviewed_note` — each emit a ``NEXT:``
        naming the implementer or the human, never ``pr-review``. So the relay author cannot
        self-nominate, no message it writes can carry a pr-review handoff, and a literal reading
        sends **every** admission through R0-OVERRIDE to INVOKE. That is not a conservative
        wiring; it is a no-op wearing one, and it would close RES-WIRING while leaving §5.2A.7's
        entire expected effect unrealised.

        What R0-OVERRIDE is FOR is stated in its own rationale: a human summoned by R3 or R5 must
        be able to break the escalation loop by re-writing the handoff by hand (PR-review
        msg-(gate) BLOCKING-2). The discriminator that delivers that, and that this call site can
        actually evaluate, is authorship by the human identity — the same :meth:`_is_human` test
        the conductor already uses for the Tier-C carve-out. So:

        * human-authored ``NEXT: pr-review`` → ``nomination_is_self=False`` → R0-OVERRIDE →
          INVOKE now. The escape hatch works, which it does not under the literal reading either
          (there, everything invokes, so a summoned human cannot be trapped — but neither can
          anything else be deferred).
        * role-authored (the implementer's ordinary "I pushed, review it") →
          ``nomination_is_self=True`` → the R1-R7 table applies. This is the autonomous path, and
          it is the only path on which the design's savings exist.

        This departs from the docstring's parenthetical "(or any other role)" and is reported as
        a deviation rather than absorbed, because it is the single decision that determines
        whether the mechanism runs at all. Nothing about it weakens a guard: every rule it makes
        reachable ends in the conductor doing *less* (defer, don't re-fire, or stop and ask).

        The mergeable-unknown self-wake (:meth:`_post_mergeable_unknown`) is the one relay post
        that DOES end ``NEXT: pr-review``. Its author is not the human, so it reads as
        ``nomination_is_self=True`` and the table applies again on the next tick — which is the
        point: it is the conductor's own deferral, not an override.

        ``mergeable`` (T-ci-wait-misreads-conflicting-pr-as-no-ci v0.3 / v0.5')
        ---------------------------------------------------------------------

        When the read says UNKNOWN, the rollup is re-read up to :data:`MERGEABLE_REREADS` times,
        :data:`MERGEABLE_REREAD_DELAY_S` apart, before admission is asked; a re-read that fails
        keeps the last good read. The third element of the result is the UNKNOWN start recorded
        on this thread for the final read's (head, base) — ``None`` when there is none, which on
        an R1e tells the caller to write one.
        """
        if self._rollup_source is None:
            return None
        rollup = await self._rollup_source.fetch_check_rollup(pr)
        if rollup is None:
            logger.info(
                "gate admission skipped for %s: rollup unread — firing the gate (pre-wiring "
                "behaviour)",
                pr.slug,
            )
            return None
        for _ in range(MERGEABLE_REREADS):
            if rollup.head_conflicting is not None:
                break
            await asyncio.sleep(MERGEABLE_REREAD_DELAY_S)
            reread = await self._rollup_source.fetch_check_rollup(pr)
            if reread is None:
                break
            rollup = reread
        relay_bodies = [_content(msg) for msg in messages if _author(msg) == RELAY_AUTHOR]
        now = datetime.now(UTC)
        unknown_since = mergeable_unknown_since(relay_bodies, rollup.head_sha, rollup.base_sha, now)
        # R6 is keyed by (head, base) (T-enforce-develop-branch-flow-all-repos v0.2 Obj-1-1): a
        # verdict on this head counts only if it was given against the PR's base as it is now,
        # so a PR whose base moved is reviewed again against the new base. The base is read only
        # when some verdict names this head. An UNREAD base keeps the head-only R6: what R6 does
        # then is a note to the human or the merge wait, and the one R6 path that can reach a
        # merge (advisory promotion) re-reads the base and goes to the merge wait when it cannot
        # (tests/test_verdict_base_key.py).
        reviewed = verdict_heads(relay_bodies)
        self._admitted_base = None
        if normalize_sha(rollup.head_sha) in reviewed:
            current_base = await self._read_pr_base_ref(pr.slug)
            # One read per run: the R6 note and the advisory promotion reuse it.
            self._admitted_base = (pr.slug, current_base)
            if current_base is not None:
                reviewed = verdict_heads_on_base(relay_bodies, current_base)
        decision = gate_admission(
            rollup=rollup.rows,
            head_sha=normalize_sha(rollup.head_sha),
            head_committed_date=rollup.head_committed_date,
            head_pushed_at=rollup.head_pushed_at,
            now=now,
            nomination_is_self=not self._is_human(_author(latest)),
            verdict_heads=reviewed,
            implementer_routed_heads=ci_route_heads(relay_bodies),
            head_conflicting=rollup.head_conflicting,
            mergeable_unknown_since=unknown_since,
        )
        logger.info(
            "gate admission for %s: rule=%s admission=%s reason=%s",
            pr.slug,
            decision.rule,
            decision.admission.value,
            decision.reason,
        )
        return decision, rollup, unknown_since

    def _gate_tail(self, tail: str) -> str:
        """``tail``, or :data:`RECEIVING_TERMINAL` in a receiving thread (see ``__init__``)."""
        return RECEIVING_TERMINAL if self._receiving_thread else tail

    def _gate_stop_reason(self, reason: StopReason) -> StopReason:
        """A gate stop in a receiving thread is a settle: its post ends in ``STOP: done``."""
        return StopReason.SETTLED if self._receiving_thread else reason

    async def _post_admission_escalation(
        self, pr_ref: str, decision: AdmissionResult
    ) -> dict[str, Any]:
        """Post the R3 / R5 / R1d / R1f escalation so the summoned human can see WHY.

        ``decision.reason`` already names the stuck checks and which clock decided (R3), that
        the same head went red twice with no intervening push (R5), that the implementer was
        already sent back on a head that still conflicts (R1d), or how long GitHub has left
        ``mergeable`` UNKNOWN (R1f), so this adds no judgement of its own — it carries a machine
        string to a human surface. Rare by construction: R3 needs a 6 h / 12 h cap to elapse,
        R5 / R1d a second send-back on an unchanged head, R1f a 15 min UNKNOWN that two in-tick
        re-reads did not settle.
        """
        body = (
            f"{render_admission_heading(pr_ref)}\n\n"
            f"{render_admission_line(decision.admission, decision.rule)}\n\n"
            f"{decision.reason}\n\n"
            f"The gate was NOT fired. This is a machine observation of CI, not a review.\n\n"
            f"{self._gate_tail(f'NEXT: {HUMAN_TOKEN}')}"
        )
        return await self._post_as_relay(body)

    def _resolve_pr_project(self, pr: PrRef) -> PrProject:
        """The PR's project from ``clones``; unresolved when no table is wired or it fails."""
        if self._repo_projects is None:
            return PrProject(None, "none")
        try:
            return self._repo_projects().resolve(pr.owner, pr.repo)
        except Exception as exc:  # a table that cannot be read resolves nothing (fail closed)
            logger.warning("settled-PR check: repo -> project table unreadable: %r", exc)
            return PrProject(None, "none")

    async def _post_if_pr_settled(self, pr: PrRef) -> dict[str, Any] | None:
        """Post the merged / closed fact for ``pr`` and return the post, or ``None`` to go on.

        T-merged-pr-fact-never-reaches-design-thread (Bohr msg-7560 v0.4 (b)). The text and the
        hand-off come from :func:`~spirrow_mindwire.pr_event_advance.decide.lifecycle_post`, the
        function 1b's rows 3 / 4 call, so the two callers cannot drift apart.

        ``None`` means carry on to admission exactly as before. It is returned when no source is
        wired, when the read raised or did not answer, and when the PR is open or not found. A
        fact that was not read is never guessed.

        Chatroom producer surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): the intended reader is
        whoever the post's ``NEXT:`` names in this design thread — the proposer, nobody on
        ``none``, or the operator when the roster cannot name a proposer. When the thread is
        resolved by the time we write, :meth:`_post_as_relay` catches
        :class:`ThreadResolvedError` and logs a warning: disposition **(3)**, fail loudly in the
        run log. A resolved thread has no work left for this fact to advance.
        """
        if self._pr_state_source is None:
            return None
        # Imported here, not at module top: ``pr_event_advance.decide`` imports
        # ``conductor.gate_records``, whose package ``__init__`` imports this module, so a
        # top-level import is circular whenever 1b's CLI is the entry point.
        from ..pr_event_advance.decide import PR_EVENT_RELAY_AUTHOR, lifecycle_post, pr_facts_of

        try:
            state = await self._pr_state_source.fetch_pr_state(pr)
        except Exception as exc:  # a failed read is "could not see": keep the pre-change path
            logger.warning("settled-PR check: fetch_pr_state(%s) raised: %r", pr.slug, exc)
            return None
        facts = pr_facts_of(state)
        if facts is None:
            logger.info("settled-PR check skipped for %s: PR state unresolvable", pr.slug)
            return None
        try:
            proposer: str | None = derive_identity_by_role(self._roster, Role.PROPOSER)
        except RoleResolutionError:
            proposer = None
        post = lifecycle_post(
            thread_project=self._thread_ref.project_id,
            thread_id=self._thread_ref.thread_id,
            pr_project=self._resolve_pr_project(pr),
            pr_ref=pr.slug,
            pr=facts,
            proposer=proposer,
        )
        if post is None:
            return None
        logger.info("settled-PR check for %s: state=%s, gate not fired", pr.slug, facts.state)
        return await self._post_as_relay(post.render(), author=PR_EVENT_RELAY_AUTHOR)

    async def _post_already_merged(
        self, candidate: ResumeCandidate, check: ResumeCheck
    ) -> dict[str, Any]:
        """Post the ``ALREADY_MERGED`` fact for a MERGE relay's PR and hand to the proposer.

        T-guard-i-blocks-post-merge-readonly-checks (Bohr msg-11392 Obj-1-3). Facts only — the PR,
        the head the gate reviewed and GitHub merged, and the merge commit — and no instruction:
        what follows a merge is the proposer's call, so the post does not claim it is done.

        Posted under :data:`~spirrow_mindwire.pr_event_advance.decide.PR_EVENT_RELAY_AUTHOR`, as
        the settled-PR post is: it is not a gate record, so ``resume_candidate`` and the
        ``verdict_heads`` / ``ci_route_heads`` readers (all narrowed to :data:`RELAY_AUTHOR`) never
        read it, and 1b, which reads only :data:`RELAY_AUTHOR` tails, does not post the merge a
        second time. The hand-off is the one 1b's merged row uses (``NEXT: <proposer>``, or the
        3-line operator form when the roster names no proposer), never the implementer, so guard
        (i) is not involved. Pinned: tests/test_gate_resume_merge.py::test_already_merged_posts_
        the_fact_to_the_proposer_and_starts_nobody (author, hand-off, nobody started, not a
        candidate) and ::test_already_merged_with_no_proposer_uses_the_operator_form.

        Chatroom producer surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): the intended reader is
        this thread's proposer. When the thread is resolved by the time we write,
        :meth:`_post_as_relay` catches :class:`ThreadResolvedError` and logs a warning, and the
        run stops on the relay's head — disposition **(3)**, fail loudly in the run log; a
        resolved thread has no post-merge step left for this fact to start.
        """
        # Imported here for the circular-import reason :meth:`_post_if_pr_settled` gives.
        from ..pr_event_advance.decide import PR_EVENT_RELAY_AUTHOR, operator_handoff

        try:
            proposer: str | None = derive_identity_by_role(self._roster, Role.PROPOSER)
        except RoleResolutionError:
            proposer = None
        pr_ref = candidate.pr.slug
        merge_commit = check.merge_commit or "merge commit 不明"
        hand_off = f"NEXT: {proposer}" if proposer else operator_handoff(self._thread_ref.thread_id)
        body = (
            f"PR event (gate resume, {PR_EVENT_RELAY_AUTHOR}) — {pr_ref}\n\n"
            f"PR {pr_ref} は、gate が APPROVE した head {candidate.head_sha} のまま merge 済み"
            f"（merge commit {merge_commit}）。"  # noqa: RUF001
            "この head の MERGE relay から implementer は起動していない。"
            "merge の後に何をするかは proposer が判断する。\n\n"
            f"{hand_off}"
        )
        logger.info(
            "conductor.gate_resume.already_merged_posted pr=%s sha=%s", pr_ref, candidate.head_sha
        )
        return await self._post_as_relay(body, author=PR_EVENT_RELAY_AUTHOR)

    async def _post_already_reviewed_note(
        self,
        pr_ref: str,
        decision: AdmissionResult,
        rollup: CheckRollup,
        messages: list[dict[str, Any]],
        latest: dict[str, Any],
    ) -> tuple[dict[str, Any], _R6Route]:
        """Post the R6 note; return it and where it sends the run (:class:`_R6Route`).

        msg-7556 (b) / msg-7560 v0.4 (c). It moves the head off the ``pr-review`` nomination and
        says why the run stopped. The heading is :func:`render_admission_heading`, so 1b reads
        this post and reports the PR once it is merged or closed. It carries no verdict heading
        and no ci-route marker, so ``verdict_heads`` / ``ci_route_heads`` read nothing from it.

        The run goes where the head's verdict sent it. The messages are read newest first, and
        the first of these two for this head decides:

        * an advisory promotion note (its marker, :func:`advisory_promoted_route`): ``merge_wait``
          is a merge wait again; ``merge`` goes to the human, as a re-nominated MERGE relay does.
          A head is promoted at most once (v0.2 D3).
        * a verdict relay: a merge-wait relay is a merge wait (:data:`MERGE_WAIT_LINE`, which
          keeps the thread in the board's merge-wait lane, ``parked_lane``). An advisory APPROVE
          that the relay sent to the implementer for triage is PROMOTED when the implementer it
          named handed it back after it (:meth:`_advisory_triaged_relay`): the route is decided
          again by :func:`decide_relay_route` as the second advisory APPROVE on this PR, so a
          develop-bound PR with green CI goes to MERGE and every other base, or an unread base, to
          the merge wait. The gate is not fired again (T-gate-advisory-approve-pr-review-rejected-
          by-r6 v0.2; tests/test_advisory_promotion.py).

        Anything else goes to the human, as before.
        """
        head = normalize_sha(rollup.head_sha)
        # R6 fired, so some relay names this head on the current base; read that base again to
        # pick the same relay (None, an unread base, keeps the pre-base choice: newest on head).
        base_now = await self._read_pr_base_ref(pr_ref)
        merge_wait = False
        for msg in reversed(messages):
            if _author(msg) != RELAY_AUTHOR:
                continue
            body = _content(msg)
            promoted = advisory_promoted_route(body, head)
            if promoted is not None:
                merge_wait = promoted == ADVISORY_PROMOTED_MERGE_WAIT
                break
            if head in verdict_heads([body]) and (
                base_now is None or verdict_base(body) == base_now
            ):
                merge_wait = is_merge_wait_relay(body)
                break
        promote_from = self._advisory_triaged_relay(messages, pr_ref, head, base_now, latest)
        if promote_from is not None:
            return await self._post_advisory_promotion(
                pr_ref, decision, rollup, promote_from, latest
            )
        tail = f"{MERGE_WAIT_LINE}\nNEXT: {HUMAN_TOKEN}" if merge_wait else f"NEXT: {HUMAN_TOKEN}"
        tail = self._gate_tail(tail)
        merge_wait = merge_wait and not self._receiving_thread
        # T-fix-push-never-regates D3 (Bohr msg-9571): name WHO may re-nominate. R0-OVERRIDE
        # trusts the configured human identity only; "a person" read as anyone, and a hand-off
        # by ``operator`` was then refused here again (lexora msg-1127 / msg-1128). The
        # exception is not widened: the chatroom does not authenticate author strings.
        who = self._human_identity or "the configured human identity"
        merge_retry = (
            "The APPROVE on this head stands: if the merge failed, retry the merge; "
            "a re-gate is not needed.\n\n"
            if merge_wait
            else ""
        )
        body = (
            f"{render_admission_heading(pr_ref)}\n\n"
            f"{render_admission_line(decision.admission, decision.rule)}\n\n"
            f"{decision.reason}\n\n"
            f"The gate was NOT fired: head {head[:12]} already has a gate verdict in this "
            f"thread, and that verdict's hand-off stands. To review again, push a new commit, or "
            f"have {who} write `NEXT: pr-review {pr_ref}` by hand (a hand-off by any other "
            f"author, including `operator`, is self-nomination and stops here again).\n\n"
            f"{merge_retry}{tail}"
        )
        route = _R6Route.MERGE_WAIT if merge_wait else _R6Route.HUMAN
        return await self._post_as_relay(body), route

    def _advisory_triaged_relay(
        self,
        messages: list[dict[str, Any]],
        pr_ref: str,
        head: str,
        base: str | None,
        latest: dict[str, Any],
    ) -> dict[str, Any] | None:
        """The advisory-triage relay ``latest`` handed back for ``pr_ref``, or ``None``.

        :func:`~.gate_resume.find_triaged_relay` decides (v0.2 D1 (a)-(f), plus the full
        ``owner/repo#number`` match of T-advisory-approve-relay-not-resumable PR-2): the relay is
        an advisory APPROVE on the IMPLEMENTER route for this PR, ``latest`` names this PR and
        came after it, and its author is both the persona the relay named and this thread's
        implementer (Einstein msg-11439 Obj-1-1). Author strings are not authenticated (the
        chatroom's trust model); a forged hand-off can reach only the MERGE / merge-wait rows
        :func:`decide_relay_route` already has, never a merge of a PR whose base is off
        :data:`AUTO_MERGE_BASES`.
        """
        if self._receiving_thread:
            # A review-request receiving thread is never promoted: its R6 keeps the existing
            # note, ending in RECEIVING_TERMINAL and stopping as SETTLED, and no implementer is
            # dispatched (PR #675 gate round 1; tests/test_advisory_promotion.py::
            # test_8_a_receiving_thread_is_never_promoted). Explicit, not left to
            # ``_implementer_identity`` being cleared in ``__init__``.
            return None
        return find_triaged_relay(
            messages,
            pr_ref=pr_ref,
            head=head,
            base=base,
            nomination=latest,
            implementer=self._implementer_identity,
        )

    async def _post_advisory_promotion(
        self,
        pr_ref: str,
        decision: AdmissionResult,
        rollup: CheckRollup,
        relay: dict[str, Any],
        latest: dict[str, Any],
    ) -> tuple[dict[str, Any], _R6Route]:
        """Post the R6 advisory promotion note and return the route it took (v0.2 D1-D3).

        The route is :func:`decide_relay_route` for an APPROVE with these objections and one
        prior advisory APPROVE, which is the row a second advisory APPROVE would take with the
        gate fired again, here reached without firing it. ``ci_state`` is SUCCESS only when the
        rollup read for this admission is non-empty, every check is completed and none is red
        (the same sets admission uses); ``base_ref`` is the PR's base branch read through the
        orchestrator, ``None`` when it cannot be read. Both misreads fall to the merge wait.

        Reader / fallback surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): the reader is the
        implementer (MERGE) or the merge-wait list and 1b (merge wait). On a resolved thread
        :meth:`_post_as_relay` logs the refusal and returns an empty ``msg_id``: disposition (3),
        fail loudly in the run log, and the call site stops at the human.
        """
        head = normalize_sha(rollup.head_sha)
        relay_body = _content(relay)
        implementer = self._implementer_identity
        ci_state = (
            CiState.SUCCESS
            if rollup.rows
            and all(row.status == COMPLETED for row in rollup.rows)
            and not rollup_is_red(rollup.rows)
            else None
        )
        base_ref = await self._read_pr_base_ref(pr_ref)
        relay_route = advisory_promotion_route(relay_body, implementer, base_ref, ci_state)
        relay_id = _msg_id(relay) or "<unknown>"
        latest_id = _msg_id(latest) or "<unknown>"
        if relay_route is RelayRoute.MERGE and implementer:
            route = _R6Route.MERGE
            tail = (
                f"{render_merge_self_line(pr_ref, head)}\n\n"
                f"{MERGE_SELF_INSTRUCTION}\n\n"
                f"NEXT: {implementer}"
            )
            marker = render_advisory_promoted_marker(head=head, route=ADVISORY_PROMOTED_MERGE)
        else:
            route = _R6Route.MERGE_WAIT
            tail = f"{MERGE_WAIT_LINE}\nNEXT: {HUMAN_TOKEN}"
            marker = render_advisory_promoted_marker(head=head, route=ADVISORY_PROMOTED_MERGE_WAIT)
        logger.info(
            "conductor.r6.advisory_promoted pr=%s head=%s relay=%s nomination=%s base=%s ci=%s "
            "route=%s",
            pr_ref,
            head[:12],
            relay_id,
            latest_id,
            base_ref,
            ci_state,
            route.value,
        )
        body = (
            f"{render_admission_heading(pr_ref)}\n\n"
            f"{render_admission_line(decision.admission, decision.rule)}\n\n"
            f"{decision.reason}\n\n"
            f"The gate was NOT fired again: the advisory-only APPROVE on head {head[:12]} "
            f"({relay_id}) was triaged by the implementer, who handed it back in {latest_id}. "
            f"That APPROVE goes on as the second advisory APPROVE on this PR would "
            f"(base={base_ref or '<unread>'}, ci={ci_state.value if ci_state else '<not green>'})."
            f"\n\n{tail}\n\n{marker}"
        )
        return await self._post_as_relay(body), route

    async def _read_pr_base_ref(self, pr_ref: str) -> str | None:
        """The PR's base branch through the orchestrator, or ``None`` when it cannot be read.

        Optional on :class:`PrGate`: an orchestrator without ``read_base_ref`` reads as an unread
        base. Any exception counts as unread too. ``None`` routes the promotion to the merge wait,
        never to a merge (``decide_relay_route``'s ``base_ref is None`` row).
        """
        cached = self._admitted_base
        if cached is not None and cached[0] == pr_ref:
            return cached[1]
        reader = getattr(self._orchestrator, "read_base_ref", None)
        if reader is None:
            return None
        try:
            base = await reader(pr_ref)
        except Exception as exc:  # fail toward the merge wait, whatever went wrong
            logger.warning("R6 advisory promotion: could not read the base of %s: %r", pr_ref, exc)
            return None
        return base if isinstance(base, str) and base else None

    async def _post_ci_route(
        self, pr_ref: str, decision: AdmissionResult, rollup: CheckRollup
    ) -> dict[str, Any]:
        """Post the R4 CI-fix / R1c conflict dispatch, carrying the ci-route record (§5.2A.5).

        The marker is written **only here** — never on a deferral, never on a verdict relay —
        which is what keeps the thread cost of this whole mechanism at "one line, on the rare
        red / conflict". It is also the only reason R5 / R1d can exist: a deferral leaves no
        message, so the thread cannot otherwise distinguish a first send-back from a second one
        on the same head. R1c shares this one path (T-ci-wait-misreads-conflicting-pr-as-no-ci
        v0.2, Obj-1-2); ``decision.rule`` picks the instruction and the marker's ``cause``.
        """
        if decision.rule == "R1c":
            marker = render_ci_route_marker(head=rollup.head_sha, cause=CI_ROUTE_CONFLICT)
            base = rollup.base_sha[:12] or "<unread>"
            body = (
                f"{render_admission_heading(pr_ref)}\n\n"
                f"{render_admission_line(decision.admission, decision.rule)}\n\n"
                f"{rollup.head_sha[:12]} conflicts with its base (base {base}).\n\n"
                f"{decision.reason}\n\n"
                f"The gate was NOT fired — a conflicting head cannot be merged, so its CI is "
                f"not the question. Merge the PR's base branch into your branch (merge, never "
                f"rebase), resolve the conflicts, run the gate, push, and hand back with "
                f"`NEXT: pr-review {pr_ref}`.\n\n"
                f"{self._gate_tail(f'NEXT: {self._implementer_identity or HUMAN_TOKEN}')}\n\n"
                f"{marker}"
            )
            return await self._post_as_relay(body)
        failing = [row.name for row in rollup.rows if (row.conclusion or "") in RED_CONCLUSIONS]
        marker = render_ci_route_marker(
            head=rollup.head_sha,
            cause=CI_ROUTE_CI_RED,
            conclusion="failure",
            checks=failing,
        )
        checks_line = ", ".join(failing) if failing else "<no named failing check>"
        body = (
            f"{render_admission_heading(pr_ref)}\n\n"
            f"{render_admission_line(decision.admission, decision.rule)}\n\n"
            f"CI is red on {rollup.head_sha[:12]}: {checks_line}\n\n"
            f"{decision.reason}\n\n"
            f"The gate was NOT fired — there is no review verdict to act on. Fix CI and push; "
            f"the next tick re-reads the rollup on the new head.\n\n"
            f"{self._gate_tail(f'NEXT: {self._implementer_identity or HUMAN_TOKEN}')}\n\n"
            f"{marker}"
        )
        return await self._post_as_relay(body)

    async def _post_mergeable_unknown(self, pr_ref: str, rollup: CheckRollup) -> dict[str, Any]:
        """Record the first R1e on (head, base) and wake this thread's gate admission again.

        T-ci-wait-misreads-conflicting-pr-as-no-ci v0.5'. Written once per (head, base) — only
        when :func:`~.gate_records.mergeable_unknown_since` found no record — so an ordinary
        UNKNOWN, which settles inside the tick's re-reads, posts nothing, and a lasting one posts
        exactly this. The marker's ``since`` is the R1e / R1f clock; ``NEXT: pr-review`` makes
        the next tick run admission again (a relay-authored hand-off is ``nomination_is_self``).

        The first line is deliberately neither :func:`~.gate_records.render_admission_heading`
        nor :func:`~.gate_records.render_relay_heading`, and the post carries no ci-route
        marker: it is not a verdict (``verdict_heads``), not a send-back
        (``implementer_routed_heads``), and not an admission post for 1b to report on.

        Chatroom producer surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): the intended reader is
        the conductor itself on its next tick (and a person auditing why the gate waited). When
        the thread is resolved, :meth:`_post_as_relay` catches :class:`ThreadResolvedError` and
        logs it — disposition **(3)**, fail loudly in the run log: a resolved thread has no gate
        left to wait for.
        """
        now = datetime.now(UTC)
        marker = render_mergeable_unknown_marker(
            head=rollup.head_sha, base=rollup.base_sha, since=now
        )
        minutes = int(CAP_MERGE_UNKNOWN.total_seconds() // 60)
        base = rollup.base_sha[:12] or "<unread>"
        body = (
            f"ADMISSION: R1e — mergeable UNKNOWN on {rollup.head_sha[:12]} (base {base}); "
            f"waiting up to {minutes} min\n\n"
            f"GitHub has not yet said whether this head merges into its base, so the gate was "
            f"NOT fired. This is a machine observation, not a review.\n\n"
            f"{marker}\n\n"
            f"NEXT: pr-review {pr_ref}"
        )
        return await self._post_as_relay(body)

    def _to_event(
        self,
        msg: dict[str, Any],
        messages: list[dict[str, Any]],
        *,
        retry_notice: str | None = None,
        resume_notice: str | None = None,
        clone_retreat_notice: str | None = None,
        review_round: int | None = None,
        review_round_notice: str | None = None,
        conditional_proceed_notice: str | None = None,
        precedents: PreparedPrecedents | None = None,
    ) -> ChatroomEvent:
        """Build the event for ``msg``, carrying the thread as ground truth (D-3).

        ``messages`` is this round's freshly-fetched thread. The conductor has always
        read it — to decide *who* is next — and has never handed it to the role it
        woke, which is why a dispatched turn could re-ask a question its own thread
        had already answered (msg-1167 §2).

        The context rides on the **event**, deliberately, not on ``spawn_instance``:
        :meth:`run` spawns one session per identity and reuses it for every
        subsequent round, so a spawn-time snapshot would pin round one's thread for
        the life of the run — the same staleness, one layer down. The event is
        rebuilt every round, so it is the only carrier that stays current. It also
        means no Port signature changes: ``thread_context`` is an optional field on a
        value object every adapter already receives.
        """
        msg_id = _msg_id(msg)
        return ChatroomEvent(
            # thread-namespaced stable id (mirrors ChatroomWatcher) for the dispatcher's I4 dedup.
            event_id=f"{self._thread_ref.thread_id}:{msg_id}",
            event_type=EventType.NEW_MESSAGE,
            thread_ref=self._thread_ref,
            occurred_at=_parse_occurred_at(msg.get("timestamp")),
            payload=NewMessagePayload(
                msg_id=msg_id,
                author=_author(msg),
                body=_content(msg),
                parent_msg_id=msg.get("reply_to") or None,
            ),
            thread_context=build_thread_context(messages, trigger_msg_id=msg_id),
            retry_notice=retry_notice,
            thread_tags=self._thread_tags,
            resume_notice=resume_notice,
            clone_retreat_notice=clone_retreat_notice,
            review_round=review_round,
            review_round_notice=review_round_notice,
            conditional_proceed_notice=conditional_proceed_notice,
            # T-naysayer-invents-next-participant D-1: every role, every dispatch; the text is
            # built in handoff.py from the same roster resolve_handoff reads.
            roster_notice=build_roster_notice(self._roster),
            references_notice=self._references_notice(),
            precedents_notice=precedents.notice if precedents is not None else None,
            precedents_marker=precedents.marker if precedents is not None else None,
        )

    def _prepare_precedents(self, role: Role, msg: dict[str, Any]) -> PreparedPrecedents | None:
        """D-1: this turn's precedents, fetched and checked now. Never raises, never gates."""
        injector = self._precedents_injector
        if injector is None:
            return None
        try:
            return injector.prepare(
                project=self._thread_ref.project_id,
                thread_id=self._thread_ref.thread_id,
                trigger_msg_id=_msg_id(msg),
                role=role,
            )
        except Exception:
            # prepare() already maps source/check/write failures to a state; this is the guard
            # for a bug in it. No block and no marker: the turn goes ahead as before.
            logger.warning("precedents: prepare failed; dispatching without", exc_info=True)
            return None

    def _references_notice(self) -> str | None:
        """D-2 (msg-9729): this thread's observed cross-thread references from the per-tick index.

        Observation only, never gating (msg-9542 §0): an absent, unreadable or stale-schema index is
        ``None`` and the dispatch goes ahead with the prompt it had before. Read on every event so
        each round sees the latest tick's index.
        """
        path = self._references_index_path
        if path is None:
            return None
        # Lazy, like the pr_event_advance import above: thread_relations reaches the conductor
        # package through pr_event_advance.decide.
        from ..thread_relations import notice_from_index

        try:
            index = json.loads(path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return None
        except (OSError, ValueError):
            logger.warning("thread-references index unreadable at %s", path, exc_info=True)
            return None
        return notice_from_index(index, self._thread_ref.project_id, self._thread_ref.thread_id)

    def _review_round(
        self, role: Role, messages: list[dict[str, Any]]
    ) -> tuple[int | None, str | None]:
        """D2: count this naysayer turn's round from the thread; the model is never asked to.

        ``N = 1 +`` the naysayer's earlier posts here, scope = every post after the latest of them,
        whoever wrote it. Defining it that way needs no reset: a redesign is itself the delta, and
        a comment the naysayer made early only widens the scope. Non-naysayer turns get nothing.
        """
        if role is not Role.NAYSAYER:
            return None, None
        posts = [m for m in messages if roster_role(self._roster, _author(m)) is Role.NAYSAYER]
        if not posts:
            return 1, None
        round_number = len(posts) + 1
        return round_number, render_review_round_line(
            round_number, _msg_id(posts[-1]), self._hand_backs_since_go(posts)
        )

    def _hand_backs_since_go(self, naysayer_posts: list[dict[str, Any]]) -> int:
        """The naysayer's hand-backs to the proposer after its latest go to the implementer.

        Read from the handoff target alone, as ``count_dispute_rounds`` does; the body's prose is
        never parsed. A handoff to anyone else neither counts nor resets. The number is shown to
        the naysayer, whose protocol text holds the one-hand-back bound; nothing routes on it.
        """
        count = 0
        for post in naysayer_posts:
            target = resolve_handoff(
                _content(post), self._roster, next_participant=_next_participant(post)
            ).role
            if target is Role.IMPLEMENTER:
                count = 0
            elif target is Role.PROPOSER:
                count += 1
        return count

    async def _spawn(
        self, role: Role, identity: str
    ) -> SessionHandle | SpawnGaveUp | SpawnClaimRefused:
        """Spawn the session for ``identity``: the one spawn path (Bohr msg-5053 D-1..D-3).

        Session board first (design v6/v8): when a board is wired and ``role``'s adapter reports
        exit evidence, the session is declared and compared before any process exists. A claim
        that does not clear returns :class:`SpawnClaimRefused` and spawns nothing; the caller
        stops on ``StopReason.CLAIM_REFUSED`` through :meth:`_claim_refused_stop` (design v2
        §2-2, v5 §2-1; the reason was ``NO_PROGRESS`` until
        T-session-board-recover-without-claim-store D-1). A session-board refusal posts nothing
        to the thread; an identity-claim ``refused`` / ``unknown`` answer gets the claim-time
        notice of :meth:`_notify_claim_not_taken` first (T48 A3). A clear claim's uuid is the one
        the CLI session starts on.

        Returns the handle, or :class:`~.spawn_timeout.SpawnGaveUp` when every attempt timed out
        and the notice saying so landed in the thread; the caller then stops on
        ``StopReason.HUMAN`` against that notice. See :mod:`.spawn_timeout` for the rule.

        Only :class:`~spirrow_mindwire.exceptions.AdapterSpawnTimeoutError` is handled. Every
        other exception leaves here exactly as the dispatcher raised it, first attempt, no retry
        and no notice: a spawn that failed for a stated reason fails the same way again, and its
        exit 1 → quarantine path is unchanged.

        One bookkeeping addition (T-naysayer-attestation-preflight-counts-toward-stall, Bohr
        msg-10333 v2.1 D-1''): a refusal carrying
        :class:`~spirrow_mindwire.exceptions.SpawnRefusedBeforeStart`, while no role has been
        spawned in this run, is recorded in the stop slot before it propagates unchanged — that is
        what lets ``loop_runner.main`` exit 15 (launch skipped, not counted) instead of 1. Any
        other exception, a refusal after an earlier spawn, or a refusal after an earlier attempt
        timed out (its process may exist: start state unknown) records nothing.
        """
        spawn_kwargs: dict[str, Any] = {}
        gate = self._identity_claim_gate
        if gate is not None and gate.enabled:
            # T48 v6: the identity claim is taken before the board declare; anything but an
            # ``active`` answer spawns nothing (fail-closed).
            decision = await gate.acquire(
                project=self._thread_ref.project_id,
                identity=identity,
                thread_id=self._thread_ref.thread_id,
                executor=self._identity_claim_executor,
            )
            if not decision.may_spawn:
                return SpawnClaimRefused(claim=None, identity_decision=decision)
            held_claim: HeldClaim | None = None
            if decision.request is not None:
                held_claim = HeldClaim(decision=decision)
                self._held_claims[decision.request.request_id] = held_claim
                self._held_identities[decision.request.request_id] = identity
        else:
            held_claim = None
        board_dispatcher = self._board_dispatcher
        if (
            self._session_board is not None
            and board_dispatcher is not None
            and board_dispatcher.confirms_exit(role)
        ):
            claim = await self._session_board.claim(self._thread_ref.thread_id, identity)
            if not claim.may_spawn:
                if held_claim is not None:
                    held_claim.not_started = NotStartedProof.BOARD_REFUSED
                return SpawnClaimRefused(claim=claim)
            self._board_claims[identity] = claim
            self._board_refused.discard(identity)
            spawn_kwargs["cc_session_uuid"] = claim.cc_session_uuid
        for attempt in range(1, SPAWN_ATTEMPTS + 1):
            try:
                with enter_phase(self._run_phase, f"{role.value}.spawn"):
                    # One call site (tests/test_spawn_timeout_retry.py pins it). A board
                    # participant passes its declared uuid; everyone else spawns exactly as
                    # before, with no keyword at all.
                    handle = await self._dispatcher.spawn_instance(
                        self._thread_ref, role, identity, **spawn_kwargs
                    )
                self._any_role_spawned = True
                if held_claim is not None and held_claim.decision.request is not None and gate:
                    request_id = held_claim.decision.request.request_id
                    if request_id not in self._heartbeats:
                        supervisor = HeartbeatSupervisor(gate, held_claim.decision.request)
                        supervisor.start().add_done_callback(
                            functools.partial(self._on_heartbeat_done, request_id)
                        )
                        self._heartbeats[request_id] = supervisor
                return handle
            except NaysayerBackendHeld as held:
                if self._stop_slot is not None:
                    self._stop_slot.naysayer_held = held
                raise
            except SpawnRefusedBeforeStart as refused:
                if attempt == 1 and held_claim is not None:
                    # First attempt: no earlier timeout, so no process exists under this claim.
                    held_claim.not_started = NotStartedProof.REFUSED_BEFORE_START
                if attempt == 1 and identity in self._board_claims:
                    # No earlier attempt of this claim timed out, so no process exists under it.
                    self._board_refused.add(identity)
                if (
                    not self._any_role_spawned
                    and not self._spawn_start_unknown
                    and self._stop_slot is not None
                ):
                    self._stop_slot.spawn_refused = spawn_refused_record(role.value, refused)
                raise
            except AdapterSpawnTimeoutError as exc:
                self._spawn_start_unknown = True
                event = spawn_timeout_event(
                    adapter_id=exc.adapter_id,
                    instance_id=identity,
                    role=role,
                    attempt=attempt,
                    timeout_s=exc.timeout_s,
                )
                emit_spawn_timeout(event)
                if attempt < SPAWN_ATTEMPTS:
                    continue
                # Producer declaration (OBL-CHATROOM-PRODUCER-READER-SURFACE). Intended reader:
                # the human who owns this thread, who opens it because its head asked for a turn
                # that never ran. Fallback when the thread is gone: disposition (3), fail loudly.
                # ``_post_as_conductor_relay`` turns a ThreadResolvedError into an empty
                # ``msg_id``; that, a post with no ``msg_id``, or a post that raised re-raises
                # the timeout itself → exit 1 → the wrapper's quarantine and Discord alert, with
                # the ``spawn.timeout`` lines above in the log tail. The refusal is never posted
                # into another thread.
                try:
                    posted = await self._post_as_conductor_relay(render_spawn_timeout_notice(event))
                except Exception as post_exc:
                    logger.warning(
                        "spawn.timeout notice could not be posted in thread %r (%s: %s) — "
                        "re-raising the spawn timeout",
                        self._thread_ref.thread_id,
                        type(post_exc).__name__,
                        post_exc,
                    )
                    raise exc from None
                posted_id = _msg_id(posted)
                if not posted_id:
                    logger.warning(
                        "spawn.timeout notice did not land in thread %r — "
                        "re-raising the spawn timeout",
                        self._thread_ref.thread_id,
                    )
                    raise
                return SpawnGaveUp(notice_msg_id=posted_id)
        raise AssertionError("unreachable: the last attempt returns or raises")

    async def _end_board_sessions(
        self,
        sessions: dict[str, SessionHandle],
        *,
        snapshot: _CleanupSnapshot | None = None,
    ) -> None:
        """End each claimed row whose session is confirmed gone (design v8 §2-2).

        Per claim: halt the session (idempotent, so the daemon's later ``aclose`` halt is a
        no-op), read its health, and declare ``run_ended`` only on ``exit_confirmed is True``.
        A claim whose spawn was refused before start (no process ever existed) is ended without
        exit evidence. A claim whose spawn raised otherwise, a health read that raised, any other
        ``exit_confirmed``, or an end the board did not confirm leaves the row open and is
        reported (D-2). Each claim leaves ``_board_claims`` only once it is settled one way or
        the other, so a claim this loop never reached is still there for
        :meth:`_report_unresolved_claims`. Pinned by
        tests/test_conductor_session_board_wiring.py.

        ``snapshot`` is given only for the end attempt of a raised run
        (:meth:`_start_abort_cleanup`). Then each claim's outcome is written into its
        ``states``, and an
        ``Exception`` from one claim's handling is logged by type, leaves that claim
        ``PENDING`` and the loop goes on to the next claim (pinned by
        tests/test_conductor_session_board_wiring.py::test_claim_outcomes_split_within_one_attempt).
        It then also works on the snapshot's ``claims`` / ``refused`` and leaves the
        live ``_board_claims`` alone (pinned by
        tests/test_conductor_session_board_wiring.py::test_late_attempt_leaves_live_claims_alone).
        Without ``snapshot`` (a run that returned) such an exception propagates, as before.
        """
        board = self._session_board
        dispatcher = self._board_dispatcher
        if board is None or dispatcher is None:
            return
        if snapshot is not None:
            refused_set = snapshot.refused
            todo = snapshot.claims
            states: dict[str, _CleanupClaimState] | None = snapshot.states
            exits = snapshot.exits
        else:
            refused_set = frozenset(self._board_refused)
            todo = self._board_claims
            states = None
            exits = self._run_exits
        for identity, claim in list(todo.items()):
            try:
                state = await self._end_board_session(
                    board,
                    dispatcher,
                    sessions.get(identity),
                    identity in refused_set,
                    claim,
                    exits=exits,
                )
            except Exception as exc:
                if states is None:
                    raise
                logger.error(
                    "session_board.claim_cleanup_raised uuid=%s identity=%s (%s)",
                    claim.cc_session_uuid,
                    identity,
                    type(exc).__name__,
                )
                continue
            if states is not None:
                states[identity] = state
            else:
                self._board_claims.pop(identity, None)

    @staticmethod
    async def _end_board_session(
        board: SessionBoard,
        dispatcher: BoardDispatcher,
        handle: SessionHandle | None,
        refused: bool,
        claim: SessionClaim,
        *,
        exits: dict[str, bool | None] | None = None,
    ) -> _CleanupClaimState:
        """One claim of :meth:`_end_board_sessions`: end its row, or report it left open.

        The returned cleanup state is unchanged by T48 A2b-1b. Separately, the ``exit_confirmed``
        read from the session's health (``None`` when the read raised) is written into ``exits``
        under the claim's identity; a claim with no session writes nothing.
        """
        identity = claim.identity
        confirmed: bool | None = None
        if handle is None:
            if not refused:
                board.report_row_open(claim, ROW_OPEN_SPAWN_UNCONFIRMED)
                return _CleanupClaimState.LEFT_OPEN_UNCONFIRMED
            confirmed = True
        else:
            try:
                await dispatcher.halt(handle)
            except Exception as exc:
                logger.warning(
                    "session_board.halt_raised uuid=%s identity=%s (%s: %s) — reading "
                    "exit evidence anyway",
                    claim.cc_session_uuid,
                    identity,
                    type(exc).__name__,
                    exc,
                )
            try:
                confirmed = (await dispatcher.health(handle)).exit_confirmed
            except Exception as exc:
                logger.warning(
                    "session_board.health_raised uuid=%s identity=%s (%s: %s)",
                    claim.cc_session_uuid,
                    identity,
                    type(exc).__name__,
                    exc,
                )
            if exits is not None:
                exits[identity] = confirmed
        if confirmed is not True:
            board.report_row_open(claim, ROW_OPEN_EXIT_UNCONFIRMED, confirmed)
            return _CleanupClaimState.LEFT_OPEN_UNCONFIRMED
        if not await board.end(claim, END_REASON_RUN_ENDED):
            board.report_row_open(claim, ROW_OPEN_END_UNCONFIRMED, confirmed)
            return _CleanupClaimState.LEFT_OPEN_UNCONFIRMED
        return _CleanupClaimState.SETTLED

    async def _dispatch_recording(
        self,
        handle: SessionHandle,
        msg: dict[str, Any],
        messages: list[dict[str, Any]],
        *,
        role: Role,
        rounds: int,
        forced: int,
        forced_saveable: int,
        identity: str = "-",
    ) -> str | None:
        """Dispatch ``msg``; if the adapter raises, record a snapshot and re-raise unchanged.

        Budget (T-run-budget-exhausted-by-chain-dispatches-new-turn, msg-9835 D1' / msg-9837
        D3''-1): every role turn of the run is sent from here, after its session was spawned. The
        remaining budget is checked first and, when it is below the role's reserve,
        :class:`_BudgetYield` is raised before anything is sent. Nothing awaits between that
        check and entering ``<role>.dispatch``, so the role's ``query`` never starts under
        ``<role>.spawn`` or ``conductor``.

        Returns ``None`` when the turn ran. Returns the posted park notice's ``msg_id`` when the
        git-sync hook parked the thread (ADR-2026-10-09-23 unit 1): the caller then stops the run
        on ``StopReason.HUMAN`` with that id. A :class:`GitSyncDeferredError` (transient GitHub
        failure) propagates without a snapshot: it is not an adapter error, and
        ``loop_runner.main`` routes it by type to its own exit code.

        Bohr msg-4440 D-1'': the ONLY place the conductor observes an adapter delivery failure.
        It writes :class:`ConductorStopSlot` and does a bare ``raise`` — the exception's identity,
        type and chain are untouched (``loop_runner.main`` routes ``KeyboardInterrupt`` /
        ``EnvironmentTerminalError`` by type), and nothing is logged here: the single
        ``conductor stopped:`` line for this case is printed by ``loop_runner.main``.

        ``role`` is the role ``handle`` was spawned for (the dispatcher contract makes it the
        adapter's ``own_role``). It decides, with ``rounds``, whether this dispatch carries the
        T-retry-once-before-quarantine notice: see :func:`.retry_notice.retry_notice_for`.
        """
        self._check_budget(
            role.value,
            rounds=rounds,
            last_msg_id=_msg_id(msg) or None,
            forced=forced,
            forced_saveable=forced_saveable,
        )
        # Budget first, then the ledger (Einstein msg-13436 Obj-18-1): a budget stop writes no
        # ``launch_attempt``. Pinned by
        # tests/test_conductor_ledger_yield.py::test_budget_yield_writes_no_launch_attempt.
        ledger_turn_id = self._check_ledger(
            role.value,
            rounds=rounds,
            last_msg_id=_msg_id(msg) or None,
            forced=forced,
            forced_saveable=forced_saveable,
        )
        # A2b-1a: once the ledger admitted the turn, its reply is looked for after this head, from
        # this identity, at the next thread read (PR #780 gate round 1, Obj-1 / Obj-3).
        # The identity is set only together with a head (PR #780 gate round 2 advisory).
        self._role_dispatch_head = _msg_id(msg) or None
        self._role_dispatch_identity = identity if self._role_dispatch_head else None
        notice = retry_notice_for(self._retry_of, role.value, rounds=rounds)
        retreat = self._pending_clone_retreat(role)
        if role is Role.IMPLEMENTER:
            # A4: from here on a CONTINUE at the head was posted by this run's own slot.
            self._implementer_dispatched_in_run = True
        # Resume notice (v1.4): only on the first role turn this run sends, and only once.
        resume_text: str | None = None
        first_resume_dispatch = False
        if self._resume_notice is not None and not self._resume_notice_delivered:
            first_resume_dispatch = True
            resume_text = render_resume_notice(self._resume_notice)
            logger.info(
                "resume-notice summons=%s range=%s..%s: dispatching role=%s, notice=%s",
                ",".join(self._resume_notice.summons),
                self._resume_notice.main_from,
                self._resume_notice.main_to,
                role.value,
                "attached (main did not move)" if self._resume_notice.empty_range else "attached",
            )
        if self._retry_of is not None and rounds == 0:
            logger.info(
                "retry-of %s@%s: dispatching role=%s, notice=%s",
                self._retry_of.error_code,
                self._retry_of.first_failure_at,
                role.value,
                "attached" if notice is not None else "none (role not in RETRY_NOTICE_ROLES)",
            )
        unpushed = self._unpushed_dispatch_notice if role is Role.IMPLEMENTER else None
        clone_notice = (
            "\n\n".join(t for t in (retreat.text if retreat is not None else None, unpushed) if t)
            or None
        )
        turn = (
            self._run_phase.begin_turn(
                round_index=rounds,
                role=role.value,
                identity=identity,
                phase=f"{role.value}.dispatch",
            )
            if self._run_phase is not None
            else None
        )
        try:
            with enter_phase(self._run_phase, f"{role.value}.dispatch"):
                review_round, review_round_notice = self._review_round(role, messages)
                await self._dispatcher.dispatch(
                    handle,
                    self._to_event(
                        msg,
                        messages,
                        retry_notice=notice,
                        resume_notice=resume_text,
                        clone_retreat_notice=clone_notice,
                        review_round=review_round,
                        review_round_notice=review_round_notice,
                        conditional_proceed_notice=(
                            self._conditional_proceed_notice if role is Role.NAYSAYER else None
                        ),
                        precedents=self._prepare_precedents(role, msg),
                    ),
                )
        except asyncio.CancelledError:
            # A cancellation is the wall-clock budget taking the run back (msg-5498 W-1), not an
            # adapter failure. Recording a snapshot here would make ``loop_runner.main`` print an
            # ``adapter_error`` stop line and exit 1 over the run_timeout's own exit code.
            raise
        except GitSyncDeferredError:
            raise
        except GitSyncParkError as park:
            return await self._post_git_sync_park(park)
        except NaysayerBackendHeld as held:
            # D-2: recorded for the exit-16 identity check; no adapter-error snapshot, so the
            # run does not print an ``adapter_error`` stop line for a hold.
            if self._stop_slot is not None:
                self._stop_slot.naysayer_held = held
            raise
        except BaseException as exc:
            if self._stop_slot is not None:
                self._stop_slot.snapshot = ConductorStopSnapshot(
                    rounds=rounds,
                    last_msg_id=_msg_id(msg) or None,
                    forced=forced,
                    forced_saveable=forced_saveable,
                    error_code=adapter_error_code(exc),
                    resume_notice_delivered=self._resume_notice_delivered,
                )
            raise
        if ledger_turn_id is not None:
            self._record_launch_ok(role.value, ledger_turn_id)
        if turn is not None and self._run_phase is not None:
            self._run_phase.end_turn(turn)
        if first_resume_dispatch:
            # The turn was sent (the dispatch returned): the sweep may now clear its record.
            self._resume_notice_delivered = True
        if retreat is not None:
            self._clone_retreat_delivered(retreat, role)
        if unpushed is not None:
            self._unpushed_dispatch_notice = None
        return None

    def _pending_clone_retreat(self, role: Role) -> PendingNotice | None:
        """PR-1b: the thread's undelivered clone-retreat record, for the run's first implementer
        dispatch only. Observation, never gating: a read failure is ``None`` (logged inside)."""
        if role is not Role.IMPLEMENTER or self._clone_retreat_checked:
            return None
        self._clone_retreat_checked = True
        pending = load_pending_notice(self._clone_retreat_log_path, self._thread_ref.thread_id)
        if pending is not None:
            logger.info(
                "clone-retreat record %s: attached to the implementer dispatch",
                pending.record.get("record_id"),
            )
        return pending

    def _clone_retreat_delivered(self, retreat: PendingNotice, role: Role) -> None:
        """The dispatch returned, so the record reached a turn: mark it, so the next run's turn
        does not get it again. A dispatch that raised never gets here and the record stays
        pending for the retry. A failed write is a WARNING (the notice may then repeat once)."""
        path = self._clone_retreat_log_path
        if path is None:
            return
        try:
            mark_delivered(path, retreat.record, session_role=role.value)
        except Exception:
            logger.warning(
                "clone-retreat log: marking %s delivered failed",
                retreat.record.get("record_id"),
                exc_info=True,
            )

    async def _post_git_sync_park(self, park: GitSyncParkError) -> str:
        """Post the git-sync park notice into this thread; return its ``msg_id``.

        Producer declaration (OBL-CHATROOM-PRODUCER-READER-SURFACE):

        - Intended reader: the human who owns this thread. The notice's first line is
          ``git.<code>: <thread_id> <branch> <要約>`` (design v1.2 B-6) and it ends ``NEXT: human``
          so head_skip parks the thread.
        - Fallback surface when the thread is gone: disposition (3), fail loudly. A post that
          raised, was refused (``_post_as_conductor_relay`` turns a ThreadResolvedError into an
          empty ``msg_id``) or returned no ``msg_id`` raises :class:`StandDownError` carrying the
          ``git_sync.park`` event → non-zero exit → the wrapper's quarantine and Discord alert,
          with the ERROR line below in the log tail. Never posted into another thread.
        """
        event = git_sync_park_event(park, project=self._thread_ref.project_id)
        logger.error("git sync park: %s", park.reason_line)
        body = _with_stop_marker(render_git_sync_park_notice(park), event)
        try:
            posted = await self._post_as_conductor_relay(body)
        except Exception as post_exc:
            logger.warning(
                "git sync park notice could not be posted in thread %r (%s: %s)",
                self._thread_ref.thread_id,
                type(post_exc).__name__,
                post_exc,
            )
            raise StandDownError(event) from post_exc
        posted_id = _msg_id(posted)
        if not posted_id:
            raise StandDownError(event)
        return posted_id

    def _none_stop_class(
        self, handoff: Handoff, latest: dict[str, Any], stop_reason: StopReason | None
    ) -> StopClass | None:
        """Why a ``NEXT: none`` settled, for the stop line; ``None`` for every other stop.

        T-next-line-carries-who-not-why Slice 3 (msg-5179 §3): the route is SETTLED whatever the
        ``STOP:`` line says, but the stop line must not read as "settled" when nobody said why —
        an agent's ``NEXT: none`` with no valid ``STOP:`` line is written ``unclassified``. The
        human is the conductor's own rule (:meth:`_is_human`).
        """
        if stop_reason is not StopReason.SETTLED or handoff.stop_line is None:
            return None
        return classify_stop(handoff.stop_line, author_is_human=self._is_human(_author(latest)))

    async def _stand_down_if_stalled(
        self,
        round_index: int,
        latest_msg_id: str,
        target_identity: str,
        forced: int,
        forced_saveable: int,
        *,
        cause: str | None = None,
    ) -> ConductorOutcome | None:
        """T42 watchdog: stand down (STALLED notice, no spawn) or return ``None`` to go on.

        Extracted so the ordinary role path and the gate resume (:mod:`.gate_resume`) share one
        copy; the resume's silent ``resume_retry`` stops rely on it as their only bound.
        ``cause`` is the gate resume's check on this launch (:func:`_resume_cause`), carried into
        the notice; the ordinary role path passes none and its notice is unchanged.
        """
        if round_index != 0 or not is_stalled(
            launches_same_head=self._launches_same_head,
            launch_head_msg_id=self._launch_head_msg_id,
            head_msg_id=latest_msg_id,
        ):
            return None
        stall_event = stalled_event(
            project=self._thread_ref.project_id,
            thread=self._thread_ref.thread_id,
            head_msg_id=latest_msg_id,
            launches_same_head=self._launches_same_head,
            target=target_identity,
            cause=cause,
        )
        emit_stalled(stall_event)
        # Producer declaration (OBL-CHATROOM-PRODUCER-READER-SURFACE). Intended reader: the human
        # who owns this thread, who opens it because its head asked for work. Fallback when the
        # thread is gone: disposition (3), fail loudly. ``_post_as_relay`` turns a
        # ThreadResolvedError into an empty ``msg_id``; that, or any post that returns no
        # ``msg_id``, raises StalledError → exit 4 → the wrapper's quarantine and Discord alert,
        # with the ``conductor.stalled`` line above in the log tail.
        posted = await self._post_as_relay(render_stalled_notice(stall_event))
        posted_id = _msg_id(posted)
        if not posted_id:
            logger.warning(
                "conductor.stalled notice did not land in thread %r — exiting non-zero",
                self._thread_ref.thread_id,
            )
            raise StalledError(stall_event)
        return self._stop(round_index, StopReason.STALLED, posted_id, forced, forced_saveable)

    def _slices_before_implementer(self, posted: dict[str, Any]) -> bool:
        """Gate-only slice: stop before spawning the implementer on ``posted``? (msg-6313 §1').

        True only when all hold:

        - this run is a gate-lane run (``gate_only``);
        - both sources the gate resume reads are wired (msg-6316 PR-B): without them the next
          tick's resume could never be VERIFIED, so slicing would strand the work. Logged as
          ``conductor.gate_only.ignored reason=resume_unavailable`` and the run goes on inline;
        - ``posted`` is exactly what the next tick's :func:`~.gate_resume.resume_candidate` will
          accept (same function, same author / body / handoff test). This is what keeps "sliced
          but not resumable" structurally impossible: anything the resume would not pick up — a
          relay missing its verdict footer, say — is logged as ``reason=not_resumable`` and
          dispatched inline, as before. A MERGE or advisory-triage (U3') relay is resumable only
          through the merge source, so without it the slice logs ``reason=resume_unavailable``
          (tests/test_gate_resume_triage.py::test_gate_only_slices_a_triage_relay_only_when_the_
          merge_source_is_wired).

        The post itself is left as the head: no ``processed_msg_id`` is recorded for it, so the
        next tick's decide sees an unprocessed head naming the implementer (``LAUNCH lane=role``).
        """
        if not self._gate_only:
            return False
        if self._rollup_source is None or self._review_source is None or self._head_source is None:
            logger.info("conductor.gate_only.ignored reason=resume_unavailable")
            return False
        body = _content(posted)
        handoff = resolve_handoff(body, self._roster)
        candidate = resume_candidate(
            author=_author(posted),
            body=body,
            names_implementer=(
                handoff.kind is HandoffKind.ROLE and handoff.role is self._implementer_role
            ),
        )
        if candidate is None:
            logger.info("conductor.gate_only.ignored reason=not_resumable")
            return False
        if (
            candidate.kind
            in (ResumeKind.MERGE, ResumeKind.ADVISORY_TRIAGE, ResumeKind.PROMOTED_MERGE)
            and self._merge_source is None
        ):
            # A MERGE relay is resumable only through the merge source; without it the next
            # tick's check is CONTRADICTED, so slicing would strand the merge (msg-6316 PR-B).
            # Pinned: tests/test_gate_resume_merge.py::test_gate_only_slices_a_merge_relay_only_
            # when_the_merge_source_is_wired.
            logger.info("conductor.gate_only.ignored reason=resume_unavailable")
            return False
        logger.info(
            "conductor.gate_only.slice_end pr=%s kind=%s sha=%s msg=%s",
            candidate.pr.slug,
            candidate.kind.value,
            candidate.head_sha,
            _msg_id(posted),
        )
        return True

    async def _dispatch_implementer(
        self,
        sessions: dict[str, SessionHandle],
        implementer_identity: str,
        trigger: dict[str, Any],
        thread: list[dict[str, Any]],
        *,
        round_index: int,
        forced: int,
        forced_saveable: int,
    ) -> ConductorOutcome | None:
        """Spawn (or reuse) the implementer and dispatch it on ``trigger``. The one copy.

        Shared by the REQUEST_CHANGES relay, the R4 ci-route and the gate resume (msg-6316: "the
        same helper"), so a resumed implementer turn behaves exactly like one dispatched in the
        run that fired the gate. Returns a stop outcome when the spawn gave up or the git-sync
        hook parked the thread; ``None`` means the turn was dispatched.
        """
        handle = sessions.get(implementer_identity)
        if handle is None:
            spawned = await self._spawn(self._implementer_role, implementer_identity)
            if isinstance(spawned, SpawnClaimRefused):
                return self._claim_refused_stop(
                    round_index,
                    spawned,
                    _msg_id(trigger),
                    forced,
                    forced_saveable,
                )
            if isinstance(spawned, SpawnGaveUp):
                return self._stop(
                    round_index,
                    StopReason.HUMAN,
                    spawned.notice_msg_id,
                    forced,
                    forced_saveable,
                    detail="spawn_gave_up",
                )
            handle = spawned
            sessions[implementer_identity] = handle
        parked = await self._dispatch_recording(
            handle,
            trigger,
            thread,
            role=self._implementer_role,
            rounds=round_index,
            forced=forced,
            forced_saveable=forced_saveable,
            identity=implementer_identity,
        )
        if parked is not None:
            return self._stop(
                round_index,
                StopReason.HUMAN,
                parked,
                forced,
                forced_saveable,
                detail="dispatch_parked",
            )
        return None

    def _check_budget(
        self,
        role: str,
        *,
        rounds: int,
        last_msg_id: str | None,
        forced: int,
        forced_saveable: int,
    ) -> None:
        """Raise :class:`_BudgetYield` when the run cannot hold a ``role`` turn (msg-9835 D1').

        Round 1 included (Einstein msg-9834 #2): the deadline started before the launch was
        resolved and the session spawned. No budget wired (tests, library use) = always passes.
        """
        if self._run_phase is None:
            return
        short = self._run_phase.short_for(role)
        if short is None:
            return
        remaining, reserve = short
        emit_budget_yield(remaining_s=remaining, reserve_s=reserve, role=role, rounds=rounds)
        raise _BudgetYield(
            rounds=rounds,
            last_msg_id=last_msg_id,
            forced=forced,
            forced_saveable=forced_saveable,
        )

    def _check_ledger(
        self,
        role: str,
        *,
        rounds: int,
        last_msg_id: str | None,
        forced: int,
        forced_saveable: int,
    ) -> str | None:
        """Raise :class:`_LedgerYield` unless the turn's ``launch_attempt`` row was saved.

        Returns the saved row's ``turn_id`` (``None`` when no ledger is wired), so the dispatch
        can close the attempt with a ``launch_result`` once its outcome is known.

        Only role turns pass here; the PR gate is not a role turn and writes no row (Bohr
        msg-13435 §2). No ledger wired = always passes. A save that did not finish (lock,
        write or close failed) dispatches nothing: pinned by
        tests/test_conductor_ledger_yield.py::test_unsaved_launch_attempt_dispatches_nothing.
        """
        ledger = self._turn_ledger
        if ledger is None:
            return None
        turn_id = uuid.uuid4().hex
        if ledger.launch_attempt_saved(
            project=self._thread_ref.project_id,
            thread=self._thread_ref.thread_id,
            turn_id=turn_id,
            role=role,
        ):
            return turn_id
        logger.warning(
            "conductor.ledger_yield thread=%s role=%s rounds=%d: launch_attempt not saved, "
            "turn not started",
            self._thread_ref.thread_id,
            role,
            rounds,
        )
        raise _LedgerYield(
            rounds=rounds,
            last_msg_id=last_msg_id,
            forced=forced,
            forced_saveable=forced_saveable,
        )

    def _record_launch_ok(self, role: str, turn_id: str) -> None:
        """Close a saved ``launch_attempt`` after its dispatch returned (PR #743 review Obj-2).

        Only a dispatch that returned records ``ok``; a dispatch that raised or was cancelled
        leaves the attempt open, since its outcome is not established, and the evaluator then
        reads it as unresolved. A failed result write is likewise an open attempt (the ledger
        records the lost seq as a gap). Pinned by
        tests/test_conductor_ledger_yield.py::test_dispatched_turn_records_launch_result_ok and
        ::test_failed_dispatch_leaves_attempt_open.
        """
        ledger = self._turn_ledger
        if ledger is None:
            return
        from ..secretary_shadow.turn_ledger import LaunchOutcome

        ledger.launch_result(
            project=self._thread_ref.project_id,
            thread=self._thread_ref.thread_id,
            turn_id=turn_id,
            role=role,
            outcome=LaunchOutcome.OK,
        )

    def _claim_refused_stop(
        self,
        rounds: int,
        refused: SpawnClaimRefused,
        last_msg_id: str | None,
        forced: int,
        forced_saveable: int,
    ) -> ConductorOutcome:
        """Stop on :attr:`StopReason.CLAIM_REFUSED` for a claim that did not clear (msg-11737 D-1).

        The stop line names the board's verdict (``claim_verdict=``) so the sweep's notice says
        why the claim failed, and on a duplicate the first holder's uuid (``claim_holder=``), the
        row an operator would look at. T-stall-ledger-shows-symptoms-not-roots (Bohr msg-12955
        item 3): a duplicate also carries every holder with its class (``claim_holders=``, see
        :func:`_claim_holders_token`), which the sweep records in ``head_skip.json`` for the stop
        board's reason. The verdict is a :class:`ClaimVerdict` value; the holder is the
        identifier as :func:`session_board.normalize_holder` leaves it (``[0-9A-Za-z-]{1,64}``,
        or ``?`` for an unsafe one, pinned by
        tests/test_conductor_session_board_wiring.py::test_unsafe_first_holder_cannot_split_the_stop_line).
        The private token is never on the line (pinned by
        tests/test_conductor_session_board_wiring.py::test_stop_line_names_verdict_and_holder_not_token).
        """
        from .session_board import normalize_holder

        claim = refused.claim
        if claim is None:
            decision = refused.identity_decision
            verdict = decision.verdict if decision is not None else "refused"
            return self._stop(
                rounds,
                StopReason.CLAIM_REFUSED,
                last_msg_id,
                forced,
                forced_saveable,
                claim_verdict=f"identity_{verdict}",
                claim_holder=None,
            )
        # Round-4 gate (Obj-4-1): the first holder goes through the same normalization as
        # ``claim_holders=``, so a whitespace or newline in it reads ``?`` and cannot split the
        # stop line before the plural token (pinned by tests/test_conductor_session_board_wiring.py
        # ::test_unsafe_first_holder_cannot_split_the_stop_line).
        holder = (
            normalize_holder(
                claim.holders[0], claim.holder_classes[0] if claim.holder_classes else None
            )[0]
            if claim.holders
            else None
        )
        return self._stop(
            rounds,
            StopReason.CLAIM_REFUSED,
            last_msg_id,
            forced,
            forced_saveable,
            claim_verdict=claim.verdict.value,
            claim_holder=holder,
            claim_holders=_claim_holders_token(claim),
        )

    def _stop(
        self,
        rounds: int,
        reason: StopReason,
        last_msg_id: str | None,
        forced: int,
        forced_saveable: int = 0,
        *,
        stop_class: StopClass | None = None,
        yield_to: str | None = None,
        blocked_target: str | None = None,
        claim_verdict: str | None = None,
        claim_holder: str | None = None,
        claim_holders: str | None = None,
        detail: str | None = None,
        relay_post_failed: bool = False,
    ) -> ConductorOutcome:
        # ``detail=`` (T-naysayer-go-to-implementer-stalls-without-stop-record, PR-A2): the
        # stop_detail token for ``reason``. Omitted by the caller, it is the reason's only detail
        # (``default_detail``); a reason with several details and no explicit one writes no
        # ``detail=``, except ``HUMAN``, where an omitted detail raises ValueError (pinned by
        # tests/test_stop_detail.py::test_stop_without_detail_on_human_raises). A detail outside
        # ``DETAILS_BY_REASON[reason]`` raises ValueError
        # (pinned by tests/test_stop_detail.py::test_stop_rejects_detail_of_another_reason).
        # It goes after ``claim_holder=`` and before ``stop_class=``, so the existing adjacency pins
        # (``last_msg=`` then ``blocked_target=`` / ``claim_verdict=``; ``endswith`` on the trailing
        # fields) are unchanged.
        from .stop_detail import DETAILS_BY_REASON, RELAY_POST_FAILED, default_detail

        if detail is None and reason is StopReason.HUMAN:
            raise ValueError("a human stop must name its detail")
        if detail is None:
            resolved = default_detail(reason)
            detail = resolved.value if resolved is not None else None
        elif detail not in {d.value for d in DETAILS_BY_REASON[reason]}:
            raise ValueError(f"detail {detail!r} is not a detail of reason {reason.value!r}")
        # ``claim_verdict=`` / ``claim_holder=`` / ``claim_holders=`` only on CLAIM_REFUSED (see
        # :meth:`_claim_refused_stop`).
        # ``stop_class=`` is appended only on a ``NEXT: none`` settle (see ``_none_stop_class``),
        # after ``last_msg=``: the wrapper reads each ``key=`` with its own match
        # (Get-ConductorVerdict), so a field it does not know is ignored. Summon (v1.5 / v1.6):
        # ``yield_to=`` only on SUMMON_YIELD, and ``resume_notice=delivered`` whenever this run sent
        # the turn carrying the resume notice — both can appear on one line (I-SY5).
        # ``blocked_target=`` only on UNSPAWNABLE_TARGET, directly after ``last_msg=`` (msg-8709
        # D2): an ADR-11 partition key, which has no whitespace and no ``=`` (see
        # :meth:`_blocked_target`), so it reads as one token like every other field.
        logger.info(
            "conductor stopped: reason=%s rounds=%d forced_naysayer=%d "
            "forced_naysayer_saveable=%d last_msg=%s%s%s%s%s%s%s%s%s%s",
            reason.value,
            rounds,
            forced,
            forced_saveable,
            last_msg_id,
            f" blocked_target={blocked_target}" if blocked_target else "",
            f" claim_verdict={claim_verdict}" if claim_verdict else "",
            f" claim_holder={claim_holder}" if claim_holder else "",
            f" claim_holders={claim_holders}" if claim_holders else "",
            f" detail={detail}" if detail else "",
            f" {RELAY_POST_FAILED}=1" if relay_post_failed else "",
            f" stop_class={stop_class.value}" if stop_class is not None else "",
            f" yield_to={yield_to}" if yield_to else "",
            " resume_notice=delivered" if self._resume_notice_delivered else "",
        )
        self._record_stop_row(reason, last_msg_id)
        return ConductorOutcome(
            rounds=rounds,
            stop_reason=reason,
            last_msg_id=last_msg_id,
            forced_naysayer_turns=forced,
            forced_naysayer_turns_saveable=forced_saveable,
        )

    def _begin_round(self) -> None:
        """Reset the round-local stop provenance: the saved head, this round's post ids and the
        G3 prefetch flag. Pinned by
        tests/test_conductor_stop_row.py::test_begin_round_clears_round_local_provenance.
        """
        self._g3_prefetched_this_round = False
        self._round_posts = set()
        self._stop_origin = None

    def _note_role_post(self, messages: list[dict[str, Any]]) -> None:
        """Record the last role post this run caused (T48 A2b-1a; msg-14694 rule 5).

        Only a read that follows a role dispatch of this run looks: among the messages after the
        head that dispatch was sent on, the last one written by the identity it was dispatched to
        becomes :attr:`_last_role_post_id`; a post by any other participant is not this run's. A
        read with no such message leaves the earlier id as it is, so a round without a role reply
        keeps the previous round's id; a run that never dispatched a role keeps ``None`` and never
        takes a post of an earlier run. A dispatch head no longer in ``messages`` records nothing.
        Pinned by
        tests/test_conductor_last_role_post.py::test_last_role_post_survives_a_round_without_reply,
        ::test_run_without_role_reply_keeps_none, ::test_next_run_starts_empty,
        ::test_last_of_several_replies_wins and ::test_post_by_another_participant_is_not_taken.
        """
        head = self._role_dispatch_head
        identity = self._role_dispatch_identity
        if head is None:
            return
        self._role_dispatch_head = None
        self._role_dispatch_identity = None
        ids = [_msg_id(m) for m in messages]
        if head not in ids:
            return
        for m in reversed(messages[ids.index(head) + 1 :]):
            if _author(m) == identity and _msg_id(m):
                self._last_role_post_id = _msg_id(m)
                return

    def _note_round_post(self, msg_id: str | None) -> None:
        """Remember that the conductor posted ``msg_id`` in this round (msg-13621 §1 (c))."""
        if msg_id:
            self._round_posts.add(msg_id)

    def _record_stop_row(self, reason: StopReason, last_msg_id: str | None) -> None:
        """Append the R-stop row for this stop (msg-13483 §2-3); observation, never gating.

        Three cases (msg-13621 §1 (c)): ``last_msg_id`` is the head saved this round → that head
        is the origin and ``stop_msg_id`` is ``None``; ``last_msg_id`` is a post the conductor made
        in this round → the saved head is the origin and ``last_msg_id`` is ``stop_msg_id``;
        otherwise → ``origin_sha256`` is ``None`` with ``origin_unavailable``. ``s2_applied`` /
        ``common_exclusion_hit`` / ``inspected`` are ``None``: the conductor does not compute them
        (msg-13483 §3). A failure here is logged and swallowed. Pinned by
        tests/test_conductor_stop_row.py::test_stop_writes_row_with_origin_hash /
        ::test_stop_on_unsaved_head_is_origin_unavailable /
        ::test_failing_stop_ledger_does_not_change_the_stop /
        ::test_pr_gate_relay_is_the_stop_post_and_writes_no_launch_row /
        ::test_post_of_an_earlier_round_is_not_a_stop_post /
        ::test_g3_on_origin_survives_a_distinct_stop_post /
        ::test_unencodable_head_is_origin_unavailable.
        """
        ledger = self._stop_ledger
        if ledger is None:
            return
        try:
            from ..secretary_shadow.stop_ledger import (
                ORIGIN_UNAVAILABLE,
                build_stop_row,
                g3_reference,
            )

            saved = self._stop_origin
            origin_id: str | None
            origin_sha: str | None
            stop_post: str | None = None
            missing: str | None = None
            if last_msg_id and saved is not None and saved[0] == last_msg_id:
                origin_id = saved[0]
            elif last_msg_id and saved is not None and last_msg_id in self._round_posts:
                origin_id = saved[0]
                stop_post = last_msg_id
            else:
                origin_id, saved = last_msg_id, None
            origin_sha = None
            if saved is not None:
                try:
                    origin_sha = hashlib.sha256(saved[1].encode("utf-8")).hexdigest()
                except UnicodeEncodeError:  # e.g. an unpaired surrogate from JSON
                    origin_sha = None
            if origin_sha is None:
                missing = ORIGIN_UNAVAILABLE
            # G3 is matched on the origin, not on the stop post (Obj-23-1).
            on_path, result = self._g3_stop_inputs(origin_id)
            row = build_stop_row(
                project=self._thread_ref.project_id,
                thread=self._thread_ref.thread_id,
                origin_msg_id=origin_id,
                origin_sha256=origin_sha,
                origin_missing_reason=missing,
                stop_msg_id=stop_post,
                observed_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                stop_reason=reason.value,
                boundary=ledger.boundary(),
                control=self._control_state.value,
                s2_applied=False,
                common_exclusion_hit=None,
                inspected=None,
                g3=g3_reference(g3_on_path=on_path, origin_msg_id=origin_id or "", result=result),
            )
            self._pending_stop_row = row
        except Exception as exc:  # observation never gates (msg-13471 §2.3)
            logger.warning("stop ledger: row not built: %s", exc)

    async def _read_thread_for_stop(
        self,
    ) -> tuple[list[dict[str, Any]], int | None, str | None]:
        """One ``chatroom_get_thread`` read for the R-stop observation (msg-13890 §1).

        Unlike :meth:`_fetch_messages` it leaves the thread tags and owner alone, so the re-read
        changes no conductor state. A response whose shape cannot be established raises
        :class:`ValueError`, so the caller records ``stop_read_failed`` rather than an inspection:
        a non-dict envelope, ``messages`` missing or not a list, or any entry that is not a dict
        with a string ``msg_id`` and a string ``content`` (PR #758 gate round 1 Obj 2, Einstein
        Obj-29-2). A genuine empty list is a good read. Pinned by
        tests/test_conductor_stop_row.py::test_malformed_reread_response_is_stop_read_failed /
        ::test_empty_reread_list_is_a_good_read.
        """
        result = await self._mcp.call_tool(
            "chatroom_get_thread",
            {
                "project": self._thread_ref.project_id,
                "thread_id": self._thread_ref.thread_id,
                "mode": "full",
            },
        )
        if not isinstance(result, dict):
            raise ValueError("re-read response is not an object")
        raw = result.get("messages")
        if not isinstance(raw, list):
            raise ValueError("re-read response has no message list")
        messages: list[dict[str, Any]] = []
        for entry in raw:
            if not (
                isinstance(entry, dict)
                and isinstance(entry.get("msg_id"), str)
                and isinstance(entry.get("content"), str)
            ):
                raise ValueError("re-read response has a malformed message entry")
            messages.append(entry)
        thread = result.get("thread")
        meta = thread if isinstance(thread, dict) else {}
        count = meta.get("msg_count")
        last = meta.get("last_msg_id")
        return (
            messages,
            count if isinstance(count, int) and not isinstance(count, bool) else None,
            str(last) if last else None,
        )

    async def _finalize_stop_row(self) -> None:
        """Write the R-stop row ``_stop`` left in ``_pending_stop_row``, once, after one re-read.

        Observation only (Obj-28-4): the draft is taken before anything else, so it is never
        written twice or carried into a later stop; no draft or no stop ledger → nothing is read.
        A re-read that fails or exceeds :data:`STOP_REREAD_TIMEOUT_S` gives ``stop_read_failed``;
        a cancel of the run writes the row the same way and is re-raised. Pinned by
        tests/test_conductor_stop_row.py::test_stop_row_written_once_after_reread /
        ::test_no_ledger_means_no_reread / ::test_reread_failure_writes_stop_read_failed /
        ::test_observation_exception_is_contained /
        ::test_cancel_during_reread_writes_row_and_reraises.
        """
        row, self._pending_stop_row = self._pending_stop_row, None
        ledger = self._stop_ledger
        if row is None or ledger is None:
            return
        from ..secretary_shadow.stop_ledger import (
            OBSERVATION_FAILED,
            STOP_READ_FAILED,
            stop_observation,
        )

        read: tuple[list[dict[str, Any]], int | None, str | None] | None = None
        try:
            try:
                read = await self._bounded_stop_reread()
            except Exception as exc:  # includes the re-read timeout
                logger.warning("stop ledger: re-read failed: %s", type(exc).__name__)
                read = None
        except asyncio.CancelledError:
            row["observation_missing_reason"] = STOP_READ_FAILED
            self._append_stop_row(row)
            raise
        try:
            if read is None:
                row["observation_missing_reason"] = STOP_READ_FAILED
            else:
                messages, count, last = read
                row.update(
                    stop_observation(
                        messages,
                        msg_count=count,
                        last_msg_id=last,
                        origin_msg_id=row.get("origin_msg_id"),
                        origin_sha256=row.get("origin_sha256"),
                        stop_msg_id=row.get("stop_msg_id"),
                        read_at=datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        roster=self._roster,
                    )
                )
        except Exception as exc:  # observation never gates (msg-13471 §2.3)
            logger.warning("stop ledger: observation failed: %s", exc)
            row["observation_missing_reason"] = OBSERVATION_FAILED
        self._append_stop_row(row)

    async def _bounded_stop_reread(
        self,
    ) -> tuple[list[dict[str, Any]], int | None, str | None]:
        """Run :meth:`_read_thread_for_stop` as its own task, waited on for at most
        :data:`STOP_REREAD_TIMEOUT_S` (PR #758 gate round 1 Obj 3, Einstein Obj-29-1).

        The wait does not depend on the read honouring cancellation: on timeout the task is asked
        to cancel and :class:`TimeoutError` is raised at once, and a result the task produces
        afterwards is never used. A cancel of the caller also asks the task to cancel and is
        re-raised. Either way the task stays referenced in ``_stop_reread_tasks`` until it ends,
        and its outcome is collected there. A read task that ends cancelled by itself is a failed
        read (:class:`RuntimeError`), not a cancel of the caller. Pinned by
        tests/test_conductor_stop_row.py::test_reread_timeout_bounds_a_slow_to_cancel_reader /
        ::test_reread_result_after_deadline_is_not_used /
        ::test_cancel_during_reread_writes_row_and_reraises /
        ::test_reader_cancelling_itself_is_a_failed_read_not_a_cancel_of_run.
        """
        task: asyncio.Future[tuple[list[dict[str, Any]], int | None, str | None]] = (
            asyncio.ensure_future(self._read_thread_for_stop())
        )
        self._stop_reread_tasks.add(task)
        task.add_done_callback(self._collect_stop_reread)
        try:
            done, _ = await asyncio.wait({task}, timeout=STOP_REREAD_TIMEOUT_S)
        except asyncio.CancelledError:
            task.cancel()
            raise
        if task not in done:
            task.cancel()
            raise TimeoutError(f"stop re-read exceeded {STOP_REREAD_TIMEOUT_S}s")
        if task.cancelled():
            raise RuntimeError("stop re-read was cancelled")
        return task.result()

    def _collect_stop_reread(self, task: asyncio.Future[Any]) -> None:
        """Drop a finished re-read task and consume its outcome, so nothing is left unretrieved."""
        self._stop_reread_tasks.discard(task)
        if not task.cancelled():
            task.exception()

    def _flush_stop_row_unread(self) -> None:
        """Write a waiting R-stop row without a re-read (the run raised): ``stop_read_failed``."""
        row, self._pending_stop_row = self._pending_stop_row, None
        if row is None or self._stop_ledger is None:
            return
        from ..secretary_shadow.stop_ledger import STOP_READ_FAILED

        row["observation_missing_reason"] = STOP_READ_FAILED
        self._append_stop_row(row)

    def _append_stop_row(self, row: dict[str, Any]) -> None:
        ledger = self._stop_ledger
        if ledger is None:
            return
        try:
            ledger.append(row)
        except Exception as exc:  # observation never gates (msg-13471 §2.3)
            logger.warning("stop ledger: row not written: %s", exc)


class RelayPostFailedError(SystemExit):
    """Exit :data:`~.stop_detail.RELAY_POST_FAILED_EXIT_CODE`: a relay post got no msg_id.

    A missing ``msg_id`` means the post could not be confirmed, not that it was never stored:
    the chatroom may hold it (``_NoMsgIdForAuthorsMcp`` in ``tests/test_conductor_core.py``
    fakes exactly that). The conductor stops fail-safe either way.

    The stop line (with ``relay_post_failed=1``) is already written when this is raised. A
    ``SystemExit`` subclass like ``StandDownError``, so ``loop_runner.main`` re-raises it without
    a traceback and the wrapper takes its non-zero exit path (msg-11624 D3).
    """

    def __init__(self, *, detail: str) -> None:
        from .stop_detail import RELAY_POST_FAILED_EXIT_CODE

        super().__init__(RELAY_POST_FAILED_EXIT_CODE)
        self.detail = detail


def _claim_holders_token(claim: SessionClaim) -> str | None:
    """Every holder of a refused claim as ``<uuid>:<class>`` joined by ``,`` (no whitespace).

    T-stall-ledger-shows-symptoms-not-roots (Bohr msg-12955 item 3, msg-12957 Obj-2-5): the stop
    board names each holder with its class (``local_alive`` / ``local_dead`` / ``unknown``), and a
    holder is first passed through :func:`~.session_board.normalize_holder`, so a missing or
    unknown class reads ``unknown`` and an identifier that cannot be carried safely reads ``?``
    with its class kept. Board order is kept here; the reader sorts. ``None`` when there is no
    holder. The value therefore reads as one token. The private token is never part of it.
    Pinned by tests/test_claim_refusal_reason.py::test_stop_line_carries_every_holder_with_its_class
    and ::test_holder_survives_the_transport_boundary.
    """
    from .session_board import normalize_holder

    if not claim.holders:
        return None
    classes = claim.holder_classes
    parts = []
    for i, holder in enumerate(claim.holders):
        safe_uuid, klass = normalize_holder(holder, classes[i] if i < len(classes) else None)
        parts.append(f"{safe_uuid}:{klass}")
    return ",".join(parts)


class _BudgetYield(Exception):  # noqa: N818 — a control-flow signal, not an error
    """A turn was not started because the run's budget could not hold it (msg-9835 D1').

    Raised by :meth:`Conductor._check_budget` and caught only in :meth:`Conductor.run`, which
    turns it into the :attr:`StopReason.BUDGET_YIELD` stop against ``last_msg_id``.
    """

    def __init__(
        self, *, rounds: int, last_msg_id: str | None, forced: int, forced_saveable: int
    ) -> None:
        super().__init__("budget_yield")
        self.rounds = rounds
        self.last_msg_id = last_msg_id
        self.forced = forced
        self.forced_saveable = forced_saveable


def _human_detail(reason: StopReason, detail: str) -> str | None:
    """``detail`` when the stop is on :attr:`StopReason.HUMAN`, else ``None`` (the default).

    A gate stop can turn into SETTLED (receiving thread) or MERGE_WAIT, whose single detail
    ``_stop`` fills in itself; passing a human detail there would raise (pinned by
    tests/test_stop_detail.py::test_stop_rejects_detail_of_another_reason).
    """
    return detail if reason is StopReason.HUMAN else None


class _LedgerYield(Exception):  # noqa: N818 — a control-flow signal, not an error
    """A role turn was not started because its ``launch_attempt`` row was not saved.

    Raised by :meth:`Conductor._check_ledger` and caught only in :meth:`Conductor.run`, which
    turns it into the :attr:`StopReason.LEDGER_YIELD` stop against ``last_msg_id``.
    """

    def __init__(
        self, *, rounds: int, last_msg_id: str | None, forced: int, forced_saveable: int
    ) -> None:
        super().__init__("ledger_yield")
        self.rounds = rounds
        self.last_msg_id = last_msg_id
        self.forced = forced
        self.forced_saveable = forced_saveable


def _bounced_msg_ids(messages: list[dict[str, Any]]) -> frozenset[str]:
    """msg_ids the admission gate bounced (2e-1b), read from the ``conductor-relay`` notices.

    Only ``conductor-relay`` posts count, so a role quoting a notice cannot mark a message as
    bounced. Empty ids are dropped.
    """
    ids: set[str] = set()
    for msg in messages:
        if _author(msg) != CONDUCTOR_RELAY_AUTHOR:
            continue
        bounced = bounced_msg_id(_content(msg))
        if bounced:
            ids.add(bounced)
    return frozenset(ids)


def _thread_owner(result: Any) -> str | None:
    """``thread.owner`` of a ``chatroom_get_thread`` response, or None if absent/malformed."""
    thread = result.get("thread") if isinstance(result, dict) else None
    owner = thread.get("owner") if isinstance(thread, dict) else None
    return owner if isinstance(owner, str) and owner.strip() else None


def _thread_tags(result: Any) -> tuple[str, ...] | None:
    """``thread.tags`` of a ``chatroom_get_thread`` response, or None if absent/malformed.

    The measured ``mode="full"`` shape (msg-4749) carries thread metadata under
    ``thread``. Anything else is "not read", which the N-3 routing treats as marked.
    """
    thread = result.get("thread") if isinstance(result, dict) else None
    tags = thread.get("tags") if isinstance(thread, dict) else None
    if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
        return None
    return tuple(tags)


def _history_before(messages: list[dict[str, Any]], latest: dict[str, Any]) -> list[dict[str, Any]]:
    """``messages`` before ``latest`` (oldest first); all of them if ``latest`` is not found.

    The PROMOTED_MERGE resume reads the triage again from the history the promotion note
    answered (T-advisory-approve-relay-not-resumable PR-2 item 2).
    """
    latest_id = _msg_id(latest)
    for i in range(len(messages) - 1, -1, -1):
        if latest_id and _msg_id(messages[i]) == latest_id:
            return messages[:i]
    return list(messages)


def _msg_id(msg: dict[str, Any]) -> str:
    return str(msg.get("msg_id", ""))


def _author(msg: dict[str, Any]) -> str:
    return str(msg.get("author", ""))


def _content(msg: dict[str, Any]) -> str:
    return str(msg.get("content", ""))


def _next_participant(msg: dict[str, Any]) -> str | None:
    """Forwards to :func:`~spirrow_mindwire.conductor.handoff.next_participant_of` (rules there)."""
    return next_participant_of(msg)


def roster_role(roster: Mapping[str, Role], author: str) -> Role | None:
    """Resolve an author (persona name) to its role via the roster, case-insensitively."""
    direct = roster.get(author)
    if direct is not None:
        return direct
    folded = author.casefold()
    for identity, role in roster.items():
        if identity.casefold() == folded:
            return role
    return None


def _parse_occurred_at(value: Any) -> datetime:
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)  # 3.11 handles the trailing 'Z'
        except ValueError:
            pass
    return datetime.now(UTC)


__all__ = [
    "CheckRollupSource",
    "Conductor",
    "ConductorDispatcher",
    "ConductorOutcome",
    "ConductorStopSlot",
    "ConductorStopSnapshot",
    "RouteDecision",
    "StopReason",
    "adapter_error_code",
]
