"""Stage 3 autonomous-loop daemon (``mindwire-loop``) — ADR-2026-05-21-06 §4/§7.

The production console-script that assembles the Stage 3 RoleAdapter loop into a
running daemon: it wires the three production adapters into the **existing**
``Dispatcher`` + ``ChatroomWatcher`` (T13/T14) over the magickit chatroom and
runs the poll loop. This is the "last piece" the loop was missing — every
component it composes (watcher, dispatcher, registry, adapters, gateway,
orchestrator) already exists; this module only *wires and runs* them.

Two intake modes share that registry→dispatcher core (selected by ``mindwire-loop --mode``):

- ``watcher`` (default): the Phase 1 ``ChatroomWatcher`` auto-reply loop described below (msg-385
  Option A, PR #82).
- ``conductor``: the NEXT-driven single-thread design conductor (``T-cross-thread-relay-conductor``
  Tier-C decide msg-523) — :func:`build_conductor` / :func:`run_conductor` wire the PR-1
  :class:`~spirrow_mindwire.conductor.core.Conductor` (core logic, already merged) onto this same
  composition root. On the conductor path there is **no** standing auto-reply watcher (Obj1): the
  conductor reads the one task thread and serially dispatches the single ``NEXT:``-named
  participant. The PR-gate stays a synchronous ``orchestrator.fire_pr_review`` driver call (ADR-19
  N-1, already watcher-independent), so no concurrent ``_seen`` watcher engine runs alongside it.

Decided in chatroom ``T-stage3-loop-wiring`` (Bohr, msg-381 + msg-385,
embodiment terminal_coding_agent):

- **Topology (msg-385 §1, Option A)**: the canonical Phase 1 topology is **one
  auto-replying role per thread, bridged by an orchestrator** — *not* a single
  thread with three roles taking turns (msg-383 §2, retracted). The
  ``ChatroomWatcher`` dedups per ``(thread, msg_id)`` and the SDK adapters reply
  to every message, so two auto-reply roles on one thread would steal each
  other's messages / ping-pong (``tests/test_phase1_e2e_smoke.py`` docstring).
  Each :class:`~spirrow_mindwire.config.LoopWatchConfig` must therefore name a
  single auto-reply role per thread; the naysayer's PR-review runs on its own
  ``T-pr-review-<repo>-<n>`` thread, opened by
  :class:`~spirrow_mindwire.orchestrator.PrReviewOrchestrator`.
- **Scope (msg-385 §2)**: this PR is *runner only* — it does not modify any
  core (watcher ``_seen`` / dispatcher routing / adapter reply path). The
  cross-thread relay + automatic thread-kickoff + convergence detection are a
  follow-up (msg-385 §4); in this MVP a human (Takahito / main) plays the
  relay/orchestrator role across threads (the role the T16 e2e harness stands
  in for), while the PR→naysayer-review→merge-GO leg is already mechanised via
  ``PrReviewOrchestrator``.
- **Invariants (msg-385 §5)**: (a) exactly one auto-reply role per thread;
  (b) no core modification; (c) the implementer runs without an in-agent
  allow-list (what bounds it is described in the adapters/implementer.py
  module docstring) and the daemon never auto-fires merge-to-main (Tier C stays
  unreachable from the loop — ADR-2026-05-23-07).

Adapter→role routing (a Stage 3 wrinkle): the registry's Phase 1 policy is
"first qualified". ``ClaudeCodeSdkAdapter`` declares ``EXECUTE_CODE`` (the T16
dual-use case where one adapter fills both proposer and implementer), so it
would also win the IMPLEMENTER slot and shadow the
``ImplementerSdkAdapter``. We therefore run the proposer as a
:class:`Stage3ProposerAdapter` that drops ``EXECUTE_CODE`` — which is also the
correct Stage 3 model (the proposer only proposes, and may read to check what it
proposes against; only the implementer executes and writes).
:func:`build_registry` then asserts the resolution fail-loud.

Secrets / inference endpoints are resolved from the environment by the adapters
at spawn (``MINDWIRE_IMPLEMENTER_BASE_URL`` / ``MINDWIRE_LEXORA_URL`` /
``MINDWIRE_NAYSAYER_GITHUB_TOKEN``), never from TOML — see
:class:`~spirrow_mindwire.config.Stage3LoopConfig`.
"""

from __future__ import annotations

import argparse
import asyncio
import functools
import json
import logging
import os
import socket
import sys
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass, replace
from pathlib import Path

from . import precedent_usages
from .adapters._sdk_result import emit_sdk_error_marker, find_sdk_error_signal
from .adapters.claude_code_sdk import ClaudeCodeSdkAdapter, _PathScopeGuard
from .adapters.decider_lexora import build_decider
from .adapters.decider_lexora import resolve_backend as resolve_decider_backend
from .adapters.implementer import ImplementerSdkAdapter, implementer_turn_timeout_s
from .adapters.naysayer_sdk import NaysayerSdkAdapter
from .claude_code.tools.deploy_facts_server import (
    DEPLOY_FACTS_ALLOWED_TOOLS,
    DeployFactsSources,
    daemon_checkout_dir,
)
from .claude_code.tools.readonly_server import READONLY_ALLOWED_TOOLS
from .claude_code.tools.relay_server import RELAY_ALLOWED_TOOLS
from .clone_guard import (
    DIRTY_CLONE_EXIT_CODE,
    CloneGuard,
    DirtyCloneError,
    emit_dirty_clone_payload,
)
from .clone_slot import slot_index
from .clone_slot_lease import Lease, LeaseStore
from .conductor import Conductor, ConductorOutcome, LoopControlReader
from .conductor.continuation import DEFAULT_CONTINUE_CAP
from .conductor.core import (
    CONDUCTOR_RELAY_AUTHOR,
    ConductorStopSlot,
    ConductorStopSnapshot,
    StopReason,
)
from .conductor.handoff import conditional_proceed_notice
from .conductor.retry_notice import RetryOf, parse_retry_of
from .conductor.run_budget import (
    NON_IMPLEMENTER_RESERVE_S,
    YIELD_MARGIN_S,
    PostPhaseMcp,
    RunPhase,
    post_run_timeout_notice,
    run_with_budget,
    validate_budgets,
)
from .conductor.session_board import HolderNotice, RowOpenNotice, SessionBoard
from .conductor.session_claim_store import ENV_SLOT_TURN_ID, ClaimStore
from .conductor.spawn_refused import (
    SPAWN_REFUSED_BEFORE_START_EXIT_CODE,
    chain_has_spawn_refusal,
    emit_spawn_refused_payload,
)
from .conductor.stand_down import post_stand_down_notice, resolve_launch
from .conductor.summon import ResumeNotice, parse_resume_notice
from .conductor.tierc_gate import TierCGate
from .config import (
    TIERC_RULES_FILENAME,
    MindwireSettings,
    NaysayerGatingConfig,
    Stage3LoopConfig,
    TurnRelayConfig,
    load_settings,
    resolve_clone_retreat_log_path,
    resolve_continuation_ledger_path,
    resolve_thread_references_index_path,
    resolve_tier_c_decisions_log_path,
    resolve_tier_c_send_log_path,
    resolve_tierc_annotations_path,
    resolve_tierc_docs_clone,
    resolve_tierc_rules_snapshot_dir,
    resolve_turn_ref_snapshot_dir,
)
from .daemon_env import daemon_venv_env_leaks
from .decider.annotation import ANNOTATING_TIERC_MODES
from .decider.etiquette_canonical import CanonicalPerTick
from .decider.etiquette_factory import (
    EtiquetteDepsFactory,
    canonical_fetch,
    load_pass_record,
)
from .decider.etiquette_guard import ETIQUETTE_HALT_FILENAME, EtiquetteHalt
from .decider.etiquette_runner import EtiquetteRunner
from .decider.rules_source import TierCRulesSource, magickit_mcp_fetcher
from .decider.verdict import TierCThresholds, TierCV2Thresholds
from .design_conditions import DesignConditionsPolicy
from .design_conditions import build_policy as build_design_conditions_policy
from .design_conditions import mode_for as conditional_proceed_mode_for
from .dispatcher.core import Dispatcher
from .dispatcher.event_log import (
    EVENT_FIELD_AUTHOR,
    EVENT_FIELD_ERROR,
    EVENT_KIND_DELIVERY_FAILED,
)
from .dispatcher.registry import InMemoryAdapterRegistry
from .executor_pool import ExecutorStateStore, LedgerError
from .executor_pool.git_version_sync import GitVersionSync
from .executor_pool.local_gate import LocalExecutorGate
from .executor_pool.report_http import HttpReportReader
from .git_sync import (
    GIT_SYNC_DEFERRED_EXIT_CODE,
    GitSyncDeferredError,
    GitSyncHook,
    emit_git_sync_deferred_payload,
)
from .github.client import (
    CheckRollup,
    CiStatus,
    EnvironmentTerminalError,
    GitHubClient,
    PrMergeFacts,
    PrRef,
    PrState,
    ReviewInfo,
    naysayer_github_token,
)
from .identity.claim_gate import IdentityClaimGate
from .lexora.hold import (
    NAYSAYER_BACKEND_HELD_EXIT_CODE,
    NaysayerBackendHeld,
    lexora_failure_for_display,
    lexora_failure_line,
    naysayer_held_payload_line,
)
from .magickit.client import McpToolCaller, StreamableHttpChatroomMcp
from .magickit.gateway import MagickitChatroomGateway
from .magickit.ledger_notes import JOURNAL_DIR_NAME, LedgerJournal
from .magickit.watcher import ChatroomWatcher, WatchSpec
from .naysayer.attach_gate import AttachSettings, attach_settings_from
from .naysayer.pr_review import NaysayerPrReviewDriver
from .naysayer.review_outbox import ReviewOutbox
from .obligations import ObligationsError, ObligationsManifest, load_manifest
from .orchestrator import PrReviewOrchestrator
from .ownership_push import routing_pusher_from_env
from .ports import RoleAdapter
from .precedents import (
    MagickitPrecedentSource,
    NoPrecedentSource,
    PrecedentsInjector,
    PrecedentSource,
)
from .preflight import (
    PREFLIGHT_DEFERRED_EXIT_CODE,
    PREFLIGHT_REFUSED_EXIT_CODE,
    PreflightDeferredError,
    PreflightError,
    emit_preflight_deferred_payload,
    emit_preflight_ok,
    emit_preflight_refused_payload,
    preflight_develop_flow,
    preflight_gate,
)
from .question_etiquette import (
    ETIQUETTE_DOCS_PATH,
    HUMAN_WORK_REQUEST_DOC_ID,
    HUMAN_WORK_REQUEST_DOCS_PATH,
    HUMAN_WORK_REQUEST_HEADING,
    CanonicalBlocks,
    CanonicalDocSource,
    PromptBlock,
    QuestionEtiquette,
)
from .repo_projects import load_repo_project_map
from .secretary_shadow.stop_ledger import STOP_LEDGER_FILENAME, StopLedger
from .secretary_shadow.turn_ledger import TURN_LEDGER_FILENAME, TurnLedger
from .slot_continuation import (
    SLOT_CONTINUE_REFUSED_EXIT_CODE,
    SlotContinuationRefused,
    build_slot_continuation_check,
    emit_slot_continue_refused_payload,
)
from .spec_pin import SpecPinMapError, SpecPinWriter, TableMapping, load_mapping
from .turn_isolation.errors import TurnIsolationStop
from .turn_isolation.gate import TurnLaunchFactory, resolve_turn_launch
from .turn_ref_snapshot import (
    REF_SNAPSHOT_UNRECORDED_EXIT_CODE,
    ContinuationScope,
    RefSnapshotUnrecordedError,
    TurnRefSnapshotStore,
    emit_ref_snapshot_unrecorded_payload,
)
from .value_objects import Capability, Event, Role, ThreadRef

logger = logging.getLogger(__name__)


class Stage3ProposerAdapter(ClaudeCodeSdkAdapter):
    """Read-only proposer for the Stage 3 loop (same model as ``main``).

    Identical to :class:`~spirrow_mindwire.adapters.claude_code_sdk.ClaudeCodeSdkAdapter`
    at runtime, but advertises only ``{READ_THREAD, POST_REPLY}`` — it
    deliberately **drops** ``EXECUTE_CODE``.

    It was text-only (``tools=[]``) until it turned out that a proposer which
    cannot open a file cannot check a claim either; see
    :data:`_BOHR_BUILTIN_TOOLS` for what the persona currently playing this
    role may read, and the block comment above that constant for why widening
    that constant does not by itself widen the role-level invariant reasoned
    about below (the role invariant is enforced on other axes — capabilities,
    the ``can_use_tool`` guard, and the persona-tool tests).

    Why: the registry's Phase 1 ``qualified_for`` is "first qualified", and the
    base adapter declares ``EXECUTE_CODE`` (T16's dual-use, one adapter filling
    both proposer and implementer). With both it and
    :class:`~spirrow_mindwire.adapters.implementer.ImplementerSdkAdapter`
    registered, the IMPLEMENTER slot would resolve to whichever was registered
    first — so the proposer could take the IMPLEMENTER slot away from
    ImplementerSdkAdapter, the only adapter that carries the implementer's
    obligations manifest, ledger tools and spawn-time checks. Dropping
    EXECUTE_CODE here makes this adapter qualify for PROPOSER only, so the
    IMPLEMENTER slot resolves unambiguously to ImplementerSdkAdapter. It is also
    the correct Stage 3 model: the proposer proposes; only the implementer
    executes code or changes the tree. (What bounds the implementer is outside
    the agent — see the adapters/implementer.py module docstring.)

    Independence is unaffected: like the base adapter this omits
    ``NAYSAYER_QUALIFIED`` (same model family as ``main``), so it can never fill
    the naysayer slot (ADR-05 §5).
    """

    adapter_id: str = "stage3-proposer"
    capabilities: frozenset[Capability] = frozenset({Capability.READ_THREAD, Capability.POST_REPLY})


@dataclass
class Stage3Loop:
    """The assembled, ready-to-run Stage 3 loop (composition root output).

    The daemon runs :attr:`watcher` (the standing role watches). The ``orchestrator``
    drives the develop→main PR-review directly via its ``NaysayerPrReviewDriver``
    (ADR-19 driver-化 unify — no naysayer watch / no watcher round-trip); firing
    ``orchestrator.fire_pr_review`` is a ``scripts/naysayer_review.py`` run's / a
    follow-up PR-event trigger's job.
    """

    mcp: McpToolCaller
    registry: InMemoryAdapterRegistry
    dispatcher: Dispatcher
    watcher: ChatroomWatcher
    orchestrator: PrReviewOrchestrator
    watches: tuple[WatchSpec, ...]

    async def aclose(self) -> None:
        """Tear the loop down cleanly: stop the watcher + close the PR-review driver's clients.

        The PR-review driver is orchestrator-held (not in the registry, so it is not swept by an
        adapter teardown), so its HTTP pools are closed here (Tier B #93 round-4) — symmetric with
        ``watcher.stop()``.
        """
        await self.watcher.stop()
        await self.orchestrator.aclose()


@dataclass
class Stage3Conductor:
    """The assembled, ready-to-run NEXT-driven conductor (conductor-mode composition root output).

    Holds the same registry→dispatcher core as :class:`Stage3Loop` but with the serial
    :class:`~spirrow_mindwire.conductor.core.Conductor` as the intake instead of the
    ``ChatroomWatcher`` auto-reply path (Obj1, msg-523): there is no standing watcher on this path.
    :meth:`run` drives the one task thread to a stop condition and returns the outcome;
    :meth:`aclose` halts the spawned adapter sessions on shutdown (symmetric with
    ``ChatroomWatcher.stop()``).
    """

    mcp: McpToolCaller
    registry: InMemoryAdapterRegistry
    dispatcher: Dispatcher
    conductor: Conductor

    async def run(self) -> ConductorOutcome:
        """Drive the configured task thread turn-by-turn until a stop condition (D-4)."""
        return await self.conductor.run()

    async def aclose(self) -> None:
        """Halt the adapter sessions the conductor spawned (clean daemon teardown).

        The conductor spawns sessions directly through the dispatcher (no watcher records the
        handles), so the dispatcher's own ``aclose`` is what tears the SDK subprocess sessions down.
        """
        await self.dispatcher.aclose()


def _thread_ref(project: str, thread_id: str) -> ThreadRef:
    """Build a :class:`ThreadRef` for a magickit chatroom thread.

    The ``chatroom_uri`` mirrors
    :meth:`~spirrow_mindwire.orchestrator.PrReviewOrchestrator.fire_pr_review`
    so threads opened by the orchestrator and threads watched from config share
    one URI shape. Only ``project_id`` / ``thread_id`` are used for MCP I/O.
    """
    return ThreadRef(
        project_id=project,
        thread_id=thread_id,
        chatroom_uri=f"magickit://chatroom/thread/{thread_id}",
    )


def build_registry(
    *,
    proposer: RoleAdapter,
    implementer: RoleAdapter,
    naysayer: RoleAdapter,
) -> InMemoryAdapterRegistry:
    """Register the three Stage 3 adapters and assert role resolution fail-loud.

    Registration order matters only for the PROPOSER slot: its required
    capabilities ``{READ_THREAD, POST_REPLY}`` are a subset of every adapter's,
    so all three "qualify" and first-qualified resolves by order — the proposer
    is registered first so it wins. IMPLEMENTER (``EXECUTE_CODE``) and NAYSAYER
    (``NAYSAYER_QUALIFIED``) are each satisfied by exactly one adapter, so they
    resolve unambiguously. The post-registration assertion turns any future
    capability/ordering drift into a loud startup failure rather than a silent
    mis-route.
    """
    registry = InMemoryAdapterRegistry()
    registry.register(proposer)
    registry.register(implementer)
    registry.register(naysayer)
    _assert_role_resolution(registry, proposer=proposer, implementer=implementer, naysayer=naysayer)
    return registry


def _assert_role_resolution(
    registry: InMemoryAdapterRegistry,
    *,
    proposer: RoleAdapter,
    implementer: RoleAdapter,
    naysayer: RoleAdapter,
) -> None:
    proposer_candidates = registry.qualified_for(Role.PROPOSER)
    if not proposer_candidates or proposer_candidates[0] is not proposer:
        raise RuntimeError(
            "PROPOSER slot did not resolve to the read-only proposer adapter "
            f"(got {[a.adapter_id for a in proposer_candidates]!r}); register the "
            "proposer first so first-qualified picks it"
        )
    implementer_candidates = registry.qualified_for(Role.IMPLEMENTER)
    if not implementer_candidates or implementer_candidates[0] is not implementer:
        raise RuntimeError(
            "IMPLEMENTER slot did not resolve to the "
            f"ImplementerSdkAdapter (got {[a.adapter_id for a in implementer_candidates]!r}); "
            "the proposer must not advertise EXECUTE_CODE (use Stage3ProposerAdapter)"
        )
    naysayer_candidates = registry.qualified_for(Role.NAYSAYER)
    if naysayer_candidates != [naysayer]:
        raise RuntimeError(
            "NAYSAYER slot must resolve to exactly the independent naysayer adapter "
            f"(got {[a.adapter_id for a in naysayer_candidates]!r}); ADR-05 §5 "
            "independence requires the naysayer to be the sole NAYSAYER_QUALIFIED adapter"
        )


# The Bohr persona (the daemon-hosted persona that currently plays the proposer
# role) designs against this repository, so it has to be able to READ it. It
# could not: the adapter passed ``tools=[]``, which disables every built-in,
# and Bohr's own turn on T-fs-delete-path-scope (msg-1197) stopped with
# "read 系 tool の実行権限が下りず、一次照合を一切行えていない" — it declined to
# design rather than guess, which is right, and then nothing moved. The Einstein
# review of that turn endorsed the refusal. So the gap is here, not there.
#
# The list is named for the persona whose tools it happens to enumerate, not
# for the role. Takahito msg-3507 ("Bohr であることと PROPOSER であることは必ずし
# も一致しない") and ADR-2026-05-27-09 (identity 4 layers) draw ``identity_name``
# (persona) and ``role`` on orthogonal axes, and the name reflects that: what
# lives here is Bohr's built-in tool面 for its current embodiment, not a
# statement about what the proposer role may carry in general.
#
# The rename is honest about naming; it is not a structural decoupling.
# :func:`build_proposer` still hardcodes this constant into the proposer role's
# adapter, so today every proposer built by this composition root gets exactly
# these tools. A future embodiment that put a different persona in the proposer
# slot would need :func:`build_proposer` to accept a persona identifier and
# look up a per-persona tool tuple — that plumbing does not yet exist.
#
# What the role invariant "a proposer role adapter cannot change the tree"
# does have is enforcement on axes independent of this constant, and those
# axes are still what stops a widening of this list from silently widening the
# role: (a) :class:`Stage3ProposerAdapter` drops ``EXECUTE_CODE`` from
# ``capabilities`` so PROPOSER is the only registry slot it qualifies for and
# the IMPLEMENTER slot resolves unambiguously to ImplementerSdkAdapter;
# (b) the ``can_use_tool`` guard injected at :func:`build_proposer` (currently
# :class:`_PathScopeGuard`, whose ``scopeable_tools`` frozenset admits only
# ``Read`` / ``Glob`` / ``Grep``, plus — by exact name, via ``mcp_tools`` — the
# read-only ``mindwire-readonly`` Magickit tools of ADR-2026-12-06-26 and the proposer-only
# ``mindwire-deploy-facts`` tools of T-guard-i-blocks-post-merge-readonly-checks) refuses
# anything it cannot bound; (c) the
# tests at :file:`tests/test_loop_runner.py` that assert Bohr's built-in tool
# 面 today does not include write/execute tools. Widening this list to add a
# new tool therefore does *not* by itself widen the role — the guard still has
# to admit the tool for it to actually run through the adapter.
#
# Read / Glob / Grep is the current persona 面. They are auto-approved because
# a call that is not auto-approved goes to an interactive permission prompt,
# and nobody is there to answer it — which is exactly the "permission denied"
# Bohr reported. That is a property of running headless, not of whether a
# guard exists: the ``can_use_tool`` guard injected below still runs on every
# call, and is where the bound lives.
_BOHR_BUILTIN_TOOLS: tuple[str, ...] = ("Read", "Glob", "Grep")


def build_proposer(
    repo_dir: Path,
    *,
    model: str | None = None,
    cli_path: Path | None = None,
    readonly_mcp: McpToolCaller | None = None,
    deploy_facts: DeployFactsSources | None = None,
    obligations: ObligationsManifest | None = None,
    etiquette: PromptBlock | None = None,
    relay: TurnRelayConfig | None = None,
) -> Stage3ProposerAdapter:
    """Proposer with read-only access to ``repo_dir`` (same model family as ``main``).

    The tool list wired here is :data:`_BOHR_BUILTIN_TOOLS` — named for the
    persona whose tools it happens to enumerate today. This function does not
    yet take a persona parameter, so it hardcodes that constant; the naming is
    honest labeling of what the constant is, not a claim that this composition
    root already dispatches on persona.

    The role-level "proposer cannot change the tree" invariant lives on other
    axes (see the block comment above the constant). The path-scope guard
    installed here is the seam that enforces the intersection — the adapter
    can only actually invoke a tool the guard admits.

    ``model`` / ``cli_path`` come from ``[loop].role_model`` /
    ``[loop].role_cli_path`` and default to None = the SDK's own choice. They
    are passed as a pair because naming a model the vendored CLI is too old for
    fails at the API, not here; ``adapters/_cli_selection`` carries the measured
    versions, and the reason the naysayer is not offered the same pair.

    ``readonly_mcp`` (ADR-2026-12-06-26) is the Magickit client the ``mindwire-readonly`` tools
    forward through. When given, the adapter attaches that in-process server and lists its tools
    in ``allowed_tools``, and the guard admits exactly those names — both from this one argument,
    so the two cannot disagree. ``None`` leaves the proposer as it was.

    ``deploy_facts`` (T-guard-i-blocks-post-merge-readonly-checks B'-1, human-approved Tier-C
    security) attaches the in-process ``mindwire-deploy-facts`` server the same way: its three
    read-only tools go into ``allowed_tools`` and the guard's exact-name set from this one
    argument. Only the proposer gets it; the implementer and the naysayer builders take no such
    argument. ``None`` attaches nothing.

    ``obligations`` / ``etiquette`` (T-question-etiquette-obligations-and-jev PR-1): the proposer's
    loop-readable obligations and the QUESTION ETIQUETTE block provider, the same two inputs the
    implementer and the design-time naysayer get. ``None`` leaves the prompt as it was.
    """
    mcp_tools: frozenset[str] = frozenset()
    if readonly_mcp is not None:
        mcp_tools |= frozenset(READONLY_ALLOWED_TOOLS)
    if deploy_facts is not None:
        mcp_tools |= frozenset(DEPLOY_FACTS_ALLOWED_TOOLS)
    # Design W (msg-13726 Obj-1): the relay tool name is admitted only when the flag is on and the
    # Magickit connection is given; the adapter still attaches it per persona at spawn.
    relay_on = relay is not None and relay.enabled and readonly_mcp is not None
    if relay_on:
        mcp_tools |= frozenset(RELAY_ALLOWED_TOOLS)
    return Stage3ProposerAdapter(
        cwd=repo_dir,
        builtin_tools=_BOHR_BUILTIN_TOOLS,
        allowed_tools=list(_BOHR_BUILTIN_TOOLS),
        model=model,
        cli_path=cli_path,
        # The scope is decided here, where the role is known — the adapter has no
        # way to tell a filesystem path from an MCP tool's URI-shaped ``path``,
        # so it is not asked to guess. `allowed_tools` auto-approves, which is
        # what makes a guard the only place a bound can live.
        can_use_tool=_PathScopeGuard(root=repo_dir, mcp_tools=mcp_tools),
        readonly_mcp=readonly_mcp,
        deploy_facts=deploy_facts,
        obligations=obligations,
        etiquette=etiquette,
        relay=relay if relay_on else None,
        relay_mcp=readonly_mcp if relay_on else None,
    )


def build_implementer(
    repo_dir: Path,
    *,
    obligations: ObligationsManifest,
    model: str | None = None,
    cli_path: Path | None = None,
    ledger_mcp: McpToolCaller | None = None,
    ledger_journal_dir: Path | None = None,
    turn_launch_factory: TurnLaunchFactory | None = None,
    readonly_mcp: McpToolCaller | None = None,
    etiquette: PromptBlock | None = None,
) -> ImplementerSdkAdapter:
    """The implementer adapter; inference base URL from env/defaults.

    ``inference_base_url`` is left to the adapter's
    ``MINDWIRE_IMPLEMENTER_BASE_URL`` resolution; the adapter **refuses to
    spawn** if it is unset (no silent fallback to ``api.anthropic.com`` — ADR-07
    §2.4), which surfaces a misconfigured daemon loudly at first watch.

    ``obligations`` is the loop-readable obligations manifest loaded at the
    composition root and passed in by injection — the adapter never reaches for a
    module-global path itself. See :func:`_load_obligations_or_exit`.

    v12 (T-auto-backgrounded-command-hangs-conductor-4h): installs the SDK
    Job Object hook exactly once here. The install is a no-op on POSIX, and
    idempotent under re-invocation — this is safe even if the composition
    root is re-entered from tests or a hot-reload. Placement here (rather
    than at module import) means a docs-only checkout that never builds an
    implementer never patches the SDK's transport module.

    ``model`` / ``cli_path`` are the same pair :func:`build_proposer` takes, from
    the same two config keys — the two roles that route to Anthropic move
    together, so a host cannot end up designing on one model and implementing on
    another without saying so.

    ``ledger_mcp`` is the Magickit client the ``mindwire-ledger`` tools forward through (thread
    ``T-silent-stops-need-a-generic-watchdog-and-a-loud-stand-down`` Bohr msg-5296 / msg-5300).
    :func:`_build_dispatcher` passes the loop's own client, so every implementer session gets the
    two ledger tools and nothing else from Magickit. Proposer and naysayer get none.

    ``ledger_journal_dir`` is where each append's recovery record is written before Magickit is
    (Bohr msg-5884 / msg-5886): ``<logs_dir>/ledger``. It is required whenever ``ledger_mcp`` is
    given; the adapter refuses a ledger without it.

    ``turn_launch_factory`` is the turn-isolation launcher route (msg-9439 W2), passed only when
    this launch's check passed (:func:`resolve_implementer_turn_launch`). ``None`` keeps the direct
    SDK spawn (INV-0).

    ``readonly_mcp`` (ADR-2026-12-06-26) attaches the in-process ``mindwire-readonly`` server
    (read-only Magickit allowlist, results redacted) next to the ledger server. ``None`` attaches
    nothing.
    """
    from .adapters import _sdk_job_hook

    _sdk_job_hook.install_hook()
    return ImplementerSdkAdapter(
        cwd=repo_dir,
        obligations=obligations,
        model=model,
        cli_path=cli_path,
        ledger_mcp=ledger_mcp,
        ledger_journal=None if ledger_journal_dir is None else LedgerJournal(ledger_journal_dir),
        turn_launch_factory=turn_launch_factory,
        readonly_mcp=readonly_mcp,
        etiquette=etiquette,
        # T-implementer-long-job-outlives-turn-budget v6 §2: a halt whose Job exit cannot be
        # confirmed ends the run with exit 7 so slot-finish does not run over a live writer.
        exit_on_unconfirmed_job=True,
    )


def build_naysayer(
    repo_dir: Path,
    *,
    obligations: ObligationsManifest,
    etiquette: PromptBlock | None = None,
) -> NaysayerSdkAdapter:
    """The single registry naysayer = the design-time agent (ADR-19 D-1 / driver-化 unify).

    The PR-review gate is no longer a registry RoleAdapter (it is the driver built by
    :func:`build_pr_review_driver`); the sole ``NAYSAYER_QUALIFIED`` adapter is this design-time
    agent (independence by distribution: ``MINDWIRE_NAYSAYER_BASE_URL`` → Lexora Gemini, resolved
    at spawn). It participates by summon, so the daemon registers it (the single-NAYSAYER
    invariant) without a standing watch.

    ``obligations`` is the loop-readable obligations manifest loaded at the
    composition root and passed in by injection.
    """
    return NaysayerSdkAdapter(cwd=repo_dir, obligations=obligations, etiquette=etiquette)


def build_question_etiquette(settings: MindwireSettings) -> QuestionEtiquette:
    """The QUESTION ETIQUETTE block provider the three roles share (T-question-etiquette PR-1).

    It reads ``docs/platform/question-etiquette.md`` from the same read-only spirrow-docs clone as
    the six articles (:func:`resolve_tierc_docs_clone`, ``origin/main``) with the same fetch
    interval. No Magickit route: Magickit serves only the six articles (``get_tierc_rules``), so
    the clone is the one route until a Magickit tool for this document exists. A missing clone or
    file is not a startup error: the block reads UNAVAILABLE and the obligation tells the role what
    to do then (``OBL-QUESTION-ETIQUETTE``).
    """
    return QuestionEtiquette(
        CanonicalDocSource(
            clone=resolve_tierc_docs_clone(settings),
            docs_path=ETIQUETTE_DOCS_PATH,
            fetch_min_interval_s=settings.decider.tierc.source.fetch_min_interval_s,
        )
    )


def build_human_work_request(question_etiquette: QuestionEtiquette) -> QuestionEtiquette:
    """The HUMAN WORK REQUEST block provider (T-distribute-human-work-request-to-roles).

    Bohr msg-15525 DECIDED 2: the same clone and fetch interval as QUESTION ETIQUETTE, path
    ``docs/platform/human-work-request.md``, heading ``HUMAN WORK REQUEST``, id
    ``platform:human-work-request``. It takes the question-etiquette provider and reuses its
    source object, so the two documents share one fetch state instead of each fetching the same
    clone (Einstein A2). The obligation ``OBL-HUMAN-WORK-REQUEST`` says what to do when the block
    reads UNAVAILABLE. pin:
    ``tests/test_question_etiquette.py::test_composition_root_builds_both_blocks_on_one_source``.
    """
    return QuestionEtiquette(
        question_etiquette.source,
        heading=HUMAN_WORK_REQUEST_HEADING,
        doc_id=HUMAN_WORK_REQUEST_DOC_ID,
        docs_path=HUMAN_WORK_REQUEST_DOCS_PATH,
    )


def build_canonical_blocks(settings: MindwireSettings) -> CanonicalBlocks:
    """The blocks the three roles read every turn, in fixed order: QUESTION ETIQUETTE, then
    HUMAN WORK REQUEST (Bohr msg-15525 DECIDED 2). Not given to the PR gate."""
    question_etiquette = build_question_etiquette(settings)
    return CanonicalBlocks([question_etiquette, build_human_work_request(question_etiquette)])


def build_etiquette_deps_factory(settings: MindwireSettings) -> EtiquetteDepsFactory:
    """The Conductor's ``etiquette_deps`` factory (T-question-etiquette step 2, msg-14360).

    The factory is built once per conductor run (the only caller is :func:`build_conductor`;
    read at 99c84143 on 2026-12-31 with ``grep -rn 'build_etiquette_deps_factory('``), so the tick
    key is constant for that run and the runner and halt live for it. The canonical text comes
    from the same clone and fetch interval as :func:`build_question_etiquette`.

    Production inference stays off (#799 Obj-1-6, fix_cut): ``infer`` is ``None`` whatever
    ``[decider.tierc] etiquette_tier`` says, until condition 1 and the Lexora deploy are
    confirmed, so the factory returns ``None`` and a non-off mode stops at D-3b row 3 with the
    existing delivery kept. Pinned by
    ``tests/test_etiquette_factory.py::test_production_builder_never_wires_inference``.
    """
    data_dir = settings.paths.data_dir
    tier = settings.decider.tierc.etiquette_tier
    halt = EtiquetteHalt(data_dir / ETIQUETTE_HALT_FILENAME)

    async def notify(text: str) -> None:
        logger.warning("etiquette notification: %s", text)

    source = CanonicalDocSource(
        clone=resolve_tierc_docs_clone(settings),
        docs_path=ETIQUETTE_DOCS_PATH,
        fetch_min_interval_s=settings.decider.tierc.source.fetch_min_interval_s,
    )
    return EtiquetteDepsFactory(
        tierc_mode=settings.decider.tierc.mode,
        tier=tier,
        runner=EtiquetteRunner(halt=halt, notify=notify),
        canonical=CanonicalPerTick(canonical_fetch(source)),
        # Production inference is not wired (Obj-1-6): no infer → the factory returns None (row 3).
        infer=None,
        pass_record=lambda: load_pass_record(data_dir),
        tick_key=lambda: 0,
    )


def _resolve_role_cli_path_or_exit(configured: Path | None) -> Path | None:
    """Check ``[loop].role_cli_path`` points at a real file — fail-closed with ``SystemExit``.

    Unset is the normal case and returns ``None`` (the SDK uses its vendored
    CLI). Set-but-wrong is checked here, at daemon startup, rather than left to
    the first spawn: the sweep runs the daemon on every tick, so a typo'd
    path would otherwise surface as a per-tick spawn failure — the shape an
    operator reads as "the loop is broken" rather than "one setting is wrong".

    The path is made **absolute** before it goes anywhere, because a relative
    one is read against two different base directories by the two things that
    consume it: this check runs in the daemon's working directory, while the SDK
    hands the string to the OS with the session's ``cwd`` (``[loop].repo_dir``)
    in play. A relative value could therefore pass here and fail at every spawn,
    or — worse — resolve to a different binary than the one that was checked.
    Resolving once, at the point the operator's string enters the program,
    removes the question rather than answering it per consumer. It also keeps
    the implementer's leftover belt on a real absolute path, which is the form
    it matches most precisely (``adapters/_sdk_job_hook`` falls back to a
    basename comparison for anything else).

    Existence and the executable bit are all that is checked. Whether the binary
    is new enough for ``role_model`` is not knowable from here without running
    it, and the API says so precisely when it is not
    (``adapters/_cli_selection``).
    """
    if configured is None:
        return None
    path = Path(configured).expanduser().resolve()
    if not path.is_file():
        raise SystemExit(
            f"loop.role_cli_path does not point at a file: {path} — set "
            "[loop].role_cli_path (or MINDWIRE_LOOP__ROLE_CLI_PATH) to the Claude Code "
            "executable the proposer/implementer sessions should run, or leave it unset "
            "to use the CLI vendored in claude-agent-sdk"
        )
    # A file that exists but cannot be executed fails at spawn, once per sweep
    # tick — the shape this guard exists to convert into one startup error. The
    # check is a no-op on Windows (``os.access`` reports X_OK for any readable
    # file there), so it buys nothing on the current loop host and everything on
    # a POSIX one; it is here because the cost of being wrong is asymmetric.
    if not os.access(path, os.X_OK):
        raise SystemExit(
            f"loop.role_cli_path is not executable: {path} — the daemon would spawn it "
            "once per tick and fail each time; fix the file's permissions, point "
            "[loop].role_cli_path at the real Claude Code executable, or leave it unset "
            "to use the CLI vendored in claude-agent-sdk"
        )
    return path


def _load_obligations_or_exit() -> ObligationsManifest:
    """Load the loop-readable obligations manifest — fail-closed with ``SystemExit``.

    The manifest (``spec/process/obligations.yaml``) holds the prompt clauses
    that bind agent behaviour at runtime; a missing or malformed manifest would
    silently degrade every session's prompt if the adapters loaded it themselves.
    The composition root loads it once at daemon startup and converts any
    :class:`~spirrow_mindwire.obligations.ObligationsError` into ``SystemExit`` so
    the daemon refuses to start rather than serving weakened prompts. This is the
    "loader 欠損時 fail-closed" invariant (Tier-C GO msg-737).
    """
    try:
        return load_manifest()
    except ObligationsError as exc:
        # No path-override mechanism is exposed here on purpose: the composition
        # root loads the in-repo manifest at its default location. Suggesting a
        # non-existent override would misdirect the operator (naysayer round-3
        # finding on this PR — "phantom path override"). Remediation is fixing
        # the manifest file, or invoking the daemon from the repo root.
        raise SystemExit(
            f"obligations manifest failed to load — daemon cannot start with a degraded "
            f"prompt set (this is fail-closed by design; fix spec/process/obligations.yaml "
            f"and retry from the repo root): {exc}"
        ) from exc


def _load_spec_pin_map_or_exit() -> TableMapping:
    """Load ``spec/process/spec_pin_map.yaml`` — fail-closed with ``SystemExit``.

    Same rule as :func:`_load_obligations_or_exit`: a malformed or inconsistent
    mapping (duplicate (project, thread), wrong keys) stops the daemon rather
    than silently pinning threads as bootstrap (T-dispatcher-thread-spec-pin-mapping
    D-1; the loader's refusals are pinned in ``tests/test_spec_pin_mapping.py``).
    """
    try:
        return load_mapping()
    except SpecPinMapError as exc:
        raise SystemExit(
            f"spec-pin mapping failed to load — daemon cannot start (fail-closed; fix "
            f"spec/process/spec_pin_map.yaml and retry): {exc}"
        ) from exc


def review_outbox_path(settings: MindwireSettings) -> Path:
    """Where the PR gate records the reviews it submitted (T-gate-records-submitted-review-id C)."""
    return settings.paths.data_dir / "pr-gate" / "review-outbox.jsonl"


def build_pr_review_driver(
    gating: NaysayerGatingConfig | None = None,
    *,
    outbox_path: Path | None = None,
    attach: AttachSettings | None = None,
) -> NaysayerPrReviewDriver:
    """The Tier B develop→main PR-review driver (Lexora one-shot + GitHub T22, env-resolved).

    ``gating`` (default-off when ``None``) supplies the PR-review debounce knobs
    (``[naysayer_gating]``): skip a re-review of an unchanged head, and cap the re-review rounds.
    ``outbox_path`` wires the review outbox; ``None`` records nothing. The outbox's durable root
    is the grandparent of ``outbox_path`` — the data dir in :func:`review_outbox_path`'s layout,
    which must already exist; the ``pr-gate`` directory below it is created and synced.
    ``attach`` supplies the code-attachment counting file and gatherer
    (:func:`~.naysayer.attach_gate.attach_settings_from`). The switch itself is always
    ``gating.attach.enabled``: a value in ``attach`` is overridden, so the loaded setting is the
    one source (``tests/test_naysayer_attach_config.py::
    test_composition_root_threads_attach_settings``). ``None`` counts nothing and gathers nothing.
    """
    g = gating or NaysayerGatingConfig()
    attach = replace(attach or AttachSettings(), enabled=g.attach.enabled)
    outbox = (
        ReviewOutbox(outbox_path, durable_root=outbox_path.parent.parent)
        if outbox_path is not None
        else None
    )
    knobs = functools.partial(
        NaysayerPrReviewDriver,
        review_outbox=outbox,
        skip_if_head_unchanged=g.skip_if_head_unchanged,
        max_review_rounds=g.max_review_rounds,
        review_login=g.review_login,
        shadow=g.shadow,
        final_check=g.final_check,
        attach=attach,
    )
    # The driver owns its default output budget; pass one only when the deployment sets it.
    if g.review_max_tokens is None:
        return knobs()
    return knobs(max_tokens=g.review_max_tokens)


def _design_conditions_policy(settings: MindwireSettings) -> DesignConditionsPolicy | None:
    """``[naysayer_gating].conditional_proceed`` + the conductor roster, or ``None`` if unset.

    The roster says who the naysayer, the implementer and the human are when the PR gate reads a
    design thread for its conditional go (T-naysayer-conditional-proceed-on-small-fixmin).
    """
    return build_design_conditions_policy(
        settings.naysayer_gating.conditional_proceed,
        settings.conductor.roster,
        human_identity=settings.conductor.human_identity,
        # The PR repo's project for a bare ``Thread:`` id (#525 RC), as 1b / 1c read it.
        repo_projects=functools.partial(
            load_repo_project_map, settings.paths.config_dir / "sweep.json"
        ),
    )


def _conditional_proceed_notice(settings: MindwireSettings, project: str) -> str | None:
    """The naysayer's conditional-exit notice for ``project``, or ``None`` (not offered).

    Offered only while the project's ``[naysayer_gating].conditional_proceed`` is ``issuing``;
    absent, ``verify_only`` and any unknown value offer nothing (msg-7960 Obj-5-1). The PR gate
    reads the same key through :func:`_design_conditions_policy` and keeps verifying in every
    state but absent, so stopping issuance never stops verification.
    """
    mode = conditional_proceed_mode_for(settings.naysayer_gating.conditional_proceed, project)
    return conditional_proceed_notice(mode.issues)


def build_watches(cfg: Stage3LoopConfig) -> tuple[WatchSpec, ...]:
    """Turn the config's watch list into :class:`WatchSpec`\\s.

    A blank ``instance_id`` is left blank so ``WatchSpec`` mints the Phase 1
    default (``mint_instance_id(role)`` = ``"{role}-1"``).
    """
    return tuple(
        WatchSpec(
            thread_ref=_thread_ref(cfg.project, w.thread_id),
            role=w.role,
            instance_id=w.instance_id,
        )
        for w in cfg.watches
    )


_LEDGER_EVENT_PREFIX = "ledger."
# Optional fields rendered on a ledger event's log line, in this order (Bohr msg-5884 item 4).
_LEDGER_LOG_FIELDS = ("prior_notes_sha256", "reason", "journal_event_id")


async def _log_event_sink(event: Event) -> None:
    """Observational event-log sink (I7): log reply.sent / delivery.failed.

    A denial record, when present, is rendered onto the same warning line. That
    placement is the point: the sweep's quarantine record captures the *wrapper log
    tail*, so a field that never reaches this line is a field nobody reads when a
    session halts (``spec/design/T-denial-detail-and-overdeny.md``).
    """
    author = event.fields.get(EVENT_FIELD_AUTHOR, "?")
    if event.kind.startswith(_LEDGER_EVENT_PREFIX):
        # Ledger events carry no author. Put the keys that match a line to its recovery record
        # (``<logs_dir>/ledger/<project>/<task>/<event_id>.json``) on the line; never the notes.
        logger.info(
            "loop event %s event_id=%s project_id=%s task_id=%s%s",
            event.kind,
            event.event_id,
            event.fields.get("project_id", "?"),
            event.fields.get("task_id", "?"),
            "".join(
                f" {key}={event.fields[key]}"
                for key in _LEDGER_LOG_FIELDS
                if event.fields.get(key) is not None
            ),
        )
    elif event.kind == EVENT_KIND_DELIVERY_FAILED:
        logger.warning(
            "loop event %s author=%s error=%s",
            event.kind,
            author,
            event.fields.get(EVENT_FIELD_ERROR),
        )
    else:
        logger.info("loop event %s author=%s", event.kind, author)


def _build_dispatcher(
    settings: MindwireSettings,
    *,
    mcp: McpToolCaller | None,
    proposer: RoleAdapter | None,
    implementer: RoleAdapter | None,
    naysayer: RoleAdapter | None,
    roster: Mapping[str, Role] | None = None,
) -> tuple[McpToolCaller, InMemoryAdapterRegistry, Dispatcher]:
    """Shared composition root for the watcher loop and the conductor.

    Resolves the MCP transport + the three production adapters (proposer / implementer / naysayer)
    from ``settings`` / the environment unless injected (tests pass fakes), then assembles the
    registry + gateway + dispatcher. Both :func:`build_loop` (watcher mode) and
    :func:`build_conductor` (conductor mode) build the *same* registry→dispatcher→gateway core; only
    the intake differs (a ``ChatroomWatcher`` vs the serial
    :class:`~spirrow_mindwire.conductor.core.Conductor`). Raises ``SystemExit`` if ``loop.repo_dir``
    is unset and an SDK adapter must be built from config.

    ``roster`` reaches the gateway, which needs it to send a ``STOP:`` line's ``disposition``
    (T-next-line-carries-who-not-why Slice 3): the wake is resolved on the roster. The conductor
    passes its roster; the watcher loop passes none and so never sends a disposition.
    """
    cfg = settings.loop
    if mcp is None:
        mcp = StreamableHttpChatroomMcp()  # MINDWIRE_MAGICKIT_MCP_URL or default

    # proposer / implementer / naysayer are all SDK adapters that operate in the repo, so any of
    # them being unset requires loop.repo_dir.
    if proposer is None or implementer is None or naysayer is None:
        if cfg.repo_dir is None:
            raise SystemExit(
                "loop.repo_dir is not configured: set [loop].repo_dir (the repo the "
                "proposer/implementer/naysayer operate in) in mindwire.toml or "
                "MINDWIRE_LOOP__REPO_DIR"
            )
        repo_dir = Path(cfg.repo_dir)
        # Load the loop-readable obligations manifest once, at the composition root, and
        # pass it into every adapter that needs it. Fail-closed (SystemExit) on missing
        # or malformed manifest — a silent degradation of the loop's actual instructions
        # would be exactly the "correct-but-invisible fail-open" that
        # spec/process/README.md warns against.
        obligations = _load_obligations_or_exit()
        etiquette = build_canonical_blocks(settings)
        role_cli_path = _resolve_role_cli_path_or_exit(cfg.role_cli_path)
        if proposer is None:
            proposer = build_proposer(
                repo_dir,
                model=cfg.role_model,
                cli_path=role_cli_path,
                readonly_mcp=mcp,
                deploy_facts=DeployFactsSources(
                    logs_dir=settings.paths.logs_dir, checkout_dir=daemon_checkout_dir()
                ),
                obligations=obligations,
                etiquette=etiquette,
                relay=settings.turn.relay,
            )
        if implementer is None:
            implementer = build_implementer(
                repo_dir,
                obligations=obligations,
                model=cfg.role_model,
                cli_path=role_cli_path,
                ledger_mcp=mcp,
                ledger_journal_dir=settings.paths.logs_dir / JOURNAL_DIR_NAME,
                turn_launch_factory=resolve_implementer_turn_launch(settings, repo_dir),
                readonly_mcp=mcp,
                etiquette=etiquette,
            )
        if naysayer is None:
            # No model / cli_path here, by design: the naysayer's independence is
            # its Lexora tier, and a newer CLI breaks that route (422). See
            # ``adapters/_cli_selection``.
            naysayer = build_naysayer(repo_dir, obligations=obligations, etiquette=etiquette)

    registry = build_registry(proposer=proposer, implementer=implementer, naysayer=naysayer)
    gateway = MagickitChatroomGateway(
        mcp,
        roster=roster,
        send_tier_c=settings.tierc_gate.send_tier_c,
        tier_c_send_log=resolve_tier_c_send_log_path(settings),
    )
    # SPEC-2026-09-20-pin-hardening-and-id-audit §2.1 D-32 / D-39: the
    # dispatcher writes `.mindwire/pin` before every implementer / naysayer
    # dispatch. The pin lives at ``<repo_root>/.mindwire/pin``, so the writer
    # is built from ``loop.repo_dir`` — the same working tree the implementer
    # / naysayer SDK adapters operate in. The (project, thread) → spec table
    # is ``spec/process/spec_pin_map.yaml``, loaded once here and fail-closed
    # (T-dispatcher-thread-spec-pin-mapping D-1); an unmapped thread gets a
    # bootstrap pin (§3-B).
    #
    # When ``cfg.repo_dir`` is None the adapters above were all pre-built by
    # the caller (tests), in which case the composition root does not know a
    # repo root and pin writing is left off — production paths always set
    # ``cfg.repo_dir`` because the ``if proposer is None or ...`` block above
    # would already have raised ``SystemExit``.
    pin_writer: SpecPinWriter | None = None
    if cfg.repo_dir is not None:
        # In the Stage 3 loop the SDK invoke's cwd IS the git checkout; a
        # resolved pin is computed in that same clone (design D-3).
        repo = Path(cfg.repo_dir)
        pin_writer = SpecPinWriter(pin_target_dir=repo, mapping=_load_spec_pin_map_or_exit())
    # T-timed-out-implementer-turn-leaves-dirty-shared-clone (design v4 D-1): refuse to dispatch
    # any role onto ``loop.repo_dir`` while it is dirty, mid-operation, or off its default branch.
    # Same condition as the pin writer: no repo_dir = adapters were injected by a test.
    clone_guard: CloneGuard | None = None
    ref_snapshot_store: TurnRefSnapshotStore | None = None
    executor_gate: LocalExecutorGate | None = None
    if cfg.repo_dir is not None:
        # A5 D-5: when this run borrowed a slot the guard judges that slot only, and the slot is
        # on the thread's branch (see CloneGuard ``slot_mode``). Decided from the lease, not from
        # ``[loop].slots_root``: a gate-lane launch borrows no slot and keeps the strict guard.
        clone_guard = CloneGuard(Path(cfg.repo_dir), slot_mode=_runs_in_borrowed_slot(settings))
        # T-check-pushed-misreads-narrow-fetch-refspec-and-stale-branches D-2' 1: every
        # implementer launch records its starting ref state before the adapter runs.
        # A4 (msg-9400 §4): slot mode does not use the launch ref snapshot; the turn end's
        # ledger row decides continuation instead (:mod:`spirrow_mindwire.slot_continuation`).
        if settings.loop.slots_root is None:
            ref_snapshot_store = TurnRefSnapshotStore(resolve_turn_ref_snapshot_dir(settings))
        executor_gate = build_executor_gate(settings)
    dispatcher = Dispatcher(
        registry=registry,
        gateway=gateway,
        event_sink=_log_event_sink,
        spec_pin_writer=pin_writer,
        clone_guard=clone_guard,
        git_sync=build_git_sync_hook(settings),
        ref_snapshot_store=ref_snapshot_store,
        executor_gate=executor_gate,
    )
    return mcp, registry, dispatcher


def build_executor_gate(settings: MindwireSettings) -> LocalExecutorGate:
    """The executor selector for the local dispatch path (ADR-2026-10-09-23 §7 (d), unit 4a-2).

    No ``[executors]`` → the implicit ledger (this machine, ``*``, slots 1, local), no state file.
    An explicit ledger that must not run (:class:`~.executor_pool.LedgerError`) stops startup.
    With remote rows (unit 4c-2) the reports are read from ``[executor_pool].magickit_url`` and
    the wanted version is the ``executor/v*`` tag this Conductor's checkout is on; neither is
    touched without them.
    """
    pool = settings.executor_pool
    reader = HttpReportReader(pool.magickit_url) if pool.magickit_url else None
    try:
        return LocalExecutorGate.from_settings(
            settings.executors,
            pool,
            hostname=socket.gethostname(),
            sweep_projects=(settings.loop.project,),
            state_store=ExecutorStateStore(settings.paths.data_dir / "state"),
            reports=None if reader is None else reader.list_reports,
            want_version=_conductor_tag,
        )
    except LedgerError as exc:
        raise SystemExit(f"[executors] refused: {exc}") from exc


def _conductor_tag() -> str | None:
    """The ``executor/v*`` tag this Conductor's own checkout is on, or ``None`` (D11)."""
    return GitVersionSync(Path(__file__).resolve().parents[2]).running_version()


def _runs_in_borrowed_slot(
    settings: MindwireSettings,
    *,
    read_leases: Callable[[Path, str], Sequence[Lease]] | None = None,
) -> bool:
    """Whether ``[loop].repo_dir`` is a slot this run borrowed (A5 D-5, #603 gate Obj-1-1).

    True only on positive evidence: ``[loop].slots_root`` is set, ``repo_dir`` is
    ``<slots_root>/<repo>/slot-NN``, and ``state/slot-leases.json`` holds a lease on that slot.
    Anything else — a gate-lane launch on the shared clone with a pool configured, a path outside
    the pool, a lease file that cannot be read — is False, which keeps the strict shared-clone
    guard (fail-closed: the default-branch comparison is skipped only for a leased slot).
    """
    loop_cfg = settings.loop
    if loop_cfg.slots_root is None or loop_cfg.repo_dir is None:
        return False
    repo_dir = Path(loop_cfg.repo_dir)
    if slot_index(repo_dir.name) is None:
        return False
    repo = repo_dir.parent.name
    try:
        if os.path.normcase(os.path.abspath(repo_dir.parent.parent)) != os.path.normcase(
            os.path.abspath(loop_cfg.slots_root)
        ):
            return False
        reader = read_leases or (lambda state_dir, r: LeaseStore(state_dir).leases(r))
        leases = reader(settings.paths.data_dir / "state", repo)
    except Exception:
        logger.warning("slot lease read failed; clone guard stays strict", exc_info=True)
        return False
    return any(lease.slot == repo_dir.name for lease in leases)


def _continuation_clone_check(
    dispatcher: object,
) -> Callable[[ContinuationScope], None] | None:
    """``CloneGuard.check`` + ``check_pushed`` for the CONTINUE path, or ``None`` (fail-closed).

    ``check_pushed`` is given the launch snapshot of the CONTINUE turn as its baseline when the
    dispatcher recorded one for exactly that trigger; otherwise ``None`` (every branch judged).
    """
    guard = getattr(dispatcher, "clone_guard", None)
    if not isinstance(guard, CloneGuard):
        return None
    store = getattr(dispatcher, "ref_snapshot_store", None)

    def check(scope: ContinuationScope) -> None:
        guard.check()
        baseline = (
            store.baseline_for(scope, guard.repo_dir)
            if isinstance(store, TurnRefSnapshotStore)
            else None
        )
        guard.check_pushed(baseline=baseline)

    return check


def _slot_continuation_check(
    settings: MindwireSettings, thread_ref: ThreadRef
) -> Callable[[], None] | None:
    """The slot-mode continuation check, or ``None`` when ``[loop].slots_root`` is unset (INV-0:
    the shared clone keeps :func:`_continuation_clone_check`)."""
    loop_cfg = settings.loop
    if loop_cfg.slots_root is None or loop_cfg.repo_dir is None:
        return None
    return build_slot_continuation_check(
        slots_root=Path(loop_cfg.slots_root),
        current_slot=Path(loop_cfg.repo_dir),
        state_dir=settings.paths.data_dir / "state",
        ledger_path=resolve_continuation_ledger_path(settings),
        retreats_path=resolve_clone_retreat_log_path(settings),
        project=thread_ref.project_id,
        thread=thread_ref.thread_id,
    )


def resolve_implementer_turn_launch(
    settings: MindwireSettings,
    repo_dir: Path,
    *,
    resolve: Callable[..., TurnLaunchFactory | None] = resolve_turn_launch,
) -> TurnLaunchFactory | None:
    """The implementer's turn-isolation route for this launch (ADR-2026-10-09-23 2a wiring).

    ``[turn.isolation] user`` unset → ``None``: no check, no launcher, the direct spawn (INV-0).
    Set → the S8 check runs now, in-process, for ``repo_dir`` (msg-9439 W1); its result is this
    return value and is never written anywhere (§7.1(c)). A check that does not pass raises
    :class:`TurnIsolationStop` before any adapter exists, so neither the launcher nor the
    direct spawn can run; ``main`` turns it into exit 10 and one stop line.
    """
    return resolve(settings.turn.isolation.user, [repo_dir])


def build_git_sync_hook(settings: MindwireSettings) -> GitSyncHook | None:
    """The git-sync hook for ``[loop].repo_dir``, or ``None`` (ADR-2026-10-09-23 unit 1).

    ``None`` whenever ``[turn.git] sync`` is false — the default — or no repo_dir is known (the
    adapters were injected by a test): the dispatcher then runs no git beyond the clone guard's,
    exactly as before ``[turn.git]`` existed (INV-0). The GitHub client is the implementer's
    (author) identity, built per resolution and closed after it.
    """
    git_cfg = settings.turn.git
    if not git_cfg.sync or settings.loop.repo_dir is None:
        return None
    from .github.client import GitHubClient

    return GitSyncHook(
        Path(settings.loop.repo_dir),
        remote=git_cfg.remote,
        lfs=git_cfg.lfs,
        branch_override=git_cfg.branch_override,
        github_factory=GitHubClient,
    )


def build_loop(
    settings: MindwireSettings,
    *,
    mcp: McpToolCaller | None = None,
    proposer: RoleAdapter | None = None,
    implementer: RoleAdapter | None = None,
    naysayer: RoleAdapter | None = None,
    pr_review_driver: NaysayerPrReviewDriver | None = None,
) -> Stage3Loop:
    """Assemble the Stage 3 watcher loop from settings (composition root).

    Components may be injected (tests pass fakes); anything left ``None`` is
    built from ``settings`` / the environment. Raises ``SystemExit`` if
    ``loop.repo_dir`` is unset and an SDK adapter must be built from config.
    The ``naysayer`` is the design-time SDK agent (the sole registry NAYSAYER);
    the PR-review gate is the ``pr_review_driver`` wired into the orchestrator
    (ADR-19 driver-化 unify), not a registered adapter.
    """
    cfg = settings.loop
    mcp, registry, dispatcher = _build_dispatcher(
        settings, mcp=mcp, proposer=proposer, implementer=implementer, naysayer=naysayer
    )
    if pr_review_driver is None:
        pr_review_driver = build_pr_review_driver(
            settings.naysayer_gating,
            outbox_path=review_outbox_path(settings),
            attach=attach_settings_from(settings),
        )

    watches = build_watches(cfg)
    # Constructor watches=() — each watch is added via add_watch() in run_loop so
    # its per-watch baseline is honoured (watcher.start() applies one flag to all).
    watcher = ChatroomWatcher(mcp, dispatcher, [])
    orchestrator = PrReviewOrchestrator(
        mcp, driver=pr_review_driver, design_conditions=_design_conditions_policy(settings)
    )
    return Stage3Loop(
        mcp=mcp,
        registry=registry,
        dispatcher=dispatcher,
        watcher=watcher,
        orchestrator=orchestrator,
        watches=watches,
    )


async def run_loop(settings: MindwireSettings) -> None:
    """Build the loop, register its watches, and poll until cancelled.

    Runs the composition-root preflight (:func:`_preflight`) before the loop
    is built — a P0/P1/P2 failure raises :class:`~spirrow_mindwire.preflight.PreflightError`
    (``SystemExit``), which the daemon launcher surfaces. The premise the loop
    relies on (server-side protection of ``main``, a captive clone separate
    from the daemon's own checkout, remotes under SpirrowGames) has to hold
    before any adapter is spawned, so preflight comes first.

    Each configured watch is added with its own ``baseline`` (so a freshly
    opened task thread can be acted on with ``baseline=False``, while an ongoing
    thread uses the production-safe ``baseline=True``). ``loop.aclose()`` runs in
    ``finally`` so the SDK subprocess sessions disconnect (watcher.stop) AND the
    PR-review driver's HTTP clients close cleanly on shutdown (watcher docstring /
    msg-381 §E-1; Tier B #93 round-4 for the driver close).
    """
    cfg = settings.loop
    _preflight(cfg)
    loop = build_loop(settings)

    if not cfg.watches:
        logger.warning(
            "loop.watches is empty — the daemon will idle (no thread is being watched). "
            "Add [loop].watches entries (one auto-reply role per thread) to put it to work."
        )

    # add_watch (not start()) so each watch's baseline is applied individually.
    for spec, watch_cfg in zip(loop.watches, cfg.watches, strict=True):
        await loop.watcher.add_watch(spec, baseline=watch_cfg.baseline)

    logger.info(
        "stage3 loop started: project=%s watches=%d poll=%.1fs",
        cfg.project,
        len(loop.watches),
        cfg.poll_interval_seconds,
    )
    try:
        await loop.watcher.run(poll_interval_seconds=cfg.poll_interval_seconds)
    finally:
        await loop.aclose()


class _PerCallCheckRollupSource:
    """``CheckRollupSource`` backed by a short-lived :class:`GitHubClient`, one per admission.

    Per-call rather than a shared long-lived client, matching what the PR-review driver already
    does with its own client: the conductor has no teardown hook to close a pooled client on, and
    inventing one for a read that happens at most once per tick would buy a connection pool at
    the cost of a lifecycle that can leak.

    **Token.** The review-side identity (:func:`naysayer_github_token`), not the author one, so
    admission and the gate it admits are looking at the same repo through the same credential —
    an admission that could see a rollup the gate cannot (or the reverse) would decide on a
    world the gate does not live in. Measured 2026-09-09 on ``SpirrowGames/spirrow-mindwire``:
    the GraphQL ``statusCheckRollup.contexts`` read returns 200 with full per-check rows under
    this token.

    Never raises: :meth:`GitHubClient.fetch_check_rollup` is fail-soft to ``None`` on every error
    path, and ``None`` is the conductor's "keep the pre-wiring behaviour" signal. A scheduled
    loop must not die because GitHub was briefly unreachable.
    """

    def __init__(self, token: str | None = None) -> None:
        self._token = token

    async def fetch_check_rollup(self, pr: PrRef) -> CheckRollup | None:
        token = self._token if self._token is not None else naysayer_github_token()
        async with GitHubClient(token) as client:
            return await client.fetch_check_rollup(pr)


class _PerCallGateResumeSource:
    """``ReviewSource`` + ``PrHeadSource`` + ``MergeFactsSource`` for the gate resume.

    (:mod:`.conductor.gate_resume`; the MERGE reads: T-guard-i-blocks-post-merge-readonly-checks.)

    One client per read.

    Same shape and token as :class:`_PerCallCheckRollupSource`, so the resume reads through the
    credential the gate itself uses.

    Unlike the rollup source this one RAISES on a failed read (``fetch_pr_reviews_strict``):
    the resume must tell "no gate review on the head" (CONTRADICTED → the human) apart from
    "GitHub could not be asked" (UNAVAILABLE → retry next tick), and the fail-soft read
    collapses the two into ``[]`` (Bohr msg-6318).

    It is also the resume's ``PrHeadSource`` (T-gate-resume-private-repo-pat-forbidden-stalls,
    Bohr msg-7563 修正 1): an RC resume reads the PR head from REST ``GET /pulls/{n}`` here, with
    the same token as the reviews, instead of from the GraphQL rollup a fine-grained PAT cannot
    read on a private repo. Also fail-loud: a failed read is UNAVAILABLE, never a head.
    """

    def __init__(self, token: str | None = None) -> None:
        self._token = token

    async def fetch_pr_reviews_strict(self, pr: PrRef) -> list[ReviewInfo]:
        token = self._token if self._token is not None else naysayer_github_token()
        async with GitHubClient(token) as client:
            return await client.fetch_pr_reviews_strict(pr)

    async def fetch_pr_head_sha_strict(self, pr: PrRef) -> str:
        token = self._token if self._token is not None else naysayer_github_token()
        async with GitHubClient(token) as client:
            return await client.fetch_pr_head_sha_strict(pr)

    async def fetch_pr_merge_facts_strict(self, pr: PrRef) -> PrMergeFacts:
        """The MERGE resume's PR read (``MergeFactsSource``); fail-loud, same token."""
        token = self._token if self._token is not None else naysayer_github_token()
        async with GitHubClient(token) as client:
            return await client.fetch_pr_merge_facts_strict(pr)

    async def fetch_ci_status(self, pr: PrRef) -> CiStatus:
        """The MERGE resume's CI read: the gate's own ``fetch_ci_status``, same token."""
        token = self._token if self._token is not None else naysayer_github_token()
        async with GitHubClient(token) as client:
            return await client.fetch_ci_status(pr)


class _PerCallPrStateSource:
    """``PrStateSource`` for the settled-PR check (T-merged-pr-fact-never-reaches-design-thread).

    One client per read, and the same token as the rollup and the gate, so the check sees the PR
    through the credential the gate it may skip would have used. Never raises in practice:
    :meth:`GitHubClient.fetch_pr_state` answers ``UNRESOLVABLE`` on every failure, and the
    conductor reads that (or a raise) as "could not see" and keeps its pre-change path.
    """

    def __init__(self, token: str | None = None) -> None:
        self._token = token

    async def fetch_pr_state(self, pr: PrRef) -> PrState:
        token = self._token if self._token is not None else naysayer_github_token()
        async with GitHubClient(token) as client:
            return await client.fetch_pr_state(pr)


def _resolve_continue_cap(configured: int | None) -> int:
    """The project's configured cap, or :data:`DEFAULT_CONTINUE_CAP` when it has no key."""
    return DEFAULT_CONTINUE_CAP if configured is None else configured


async def send_precedent_usages(
    state_dir: Path,
    *,
    send: Callable[..., precedent_usages.SendReport | None] | None = None,
    deadline: float | None = None,
) -> None:
    """PR-4 D4-3: one B-7 send pass after the run, off the event loop. Never raises.

    Off unless MINDWIRE_PRECEDENT_USAGES_SEND=on (``precedent_usages.send_if_enabled``). The
    worker gets the run's ``deadline`` and a cancel event: when this await is cancelled (the
    run's budget ran out) the event is set, and the worker starts no further POST
    (tests/test_precedent_usages.py::test_cancelled_pass_starts_no_further_post). A POST
    already in flight is bounded by the time left before ``deadline``. Never raising is pinned
    by ``tests/test_precedent_usages.py::test_send_precedent_usages_never_raises``.
    """
    fn = send if send is not None else precedent_usages.send_if_enabled
    cancel = threading.Event()
    try:
        report = await asyncio.to_thread(fn, state_dir, deadline=deadline, cancel=cancel)
    except asyncio.CancelledError:
        cancel.set()
        raise
    except Exception:
        logger.warning("precedent usages: send pass failed", exc_info=True)
        return
    if report is not None:
        logger.info(
            "precedent usages: sent=%d replayed=%d rejected=%d unsendable=%d stopped=%s",
            report.sent,
            report.replayed,
            report.rejected,
            report.unsendable,
            report.stopped,
        )


#: PR-4 D4-4: the switch for the live precedents read. ``on`` after trimming, case-insensitive.
PRECEDENTS_FETCH_ENV = "MINDWIRE_PRECEDENTS_FETCH"


def precedents_source(
    mcp: McpToolCaller, environ: Mapping[str, str] | None = None
) -> PrecedentSource:
    """The source the injector reads from: magickit when the switch is ``on``, else none.

    Off by default (T-discretion-precedents-inject-into-role-turns PR-4 D4-4), pinned by
    ``tests/test_precedents_magickit_source.py::test_precedents_source_switch``.
    """
    env = os.environ if environ is None else environ
    if env.get(PRECEDENTS_FETCH_ENV, "").strip().casefold() == "on":
        return MagickitPrecedentSource(mcp)
    return NoPrecedentSource()


def build_conductor(
    settings: MindwireSettings,
    *,
    mcp: McpToolCaller | None = None,
    proposer: RoleAdapter | None = None,
    implementer: RoleAdapter | None = None,
    naysayer: RoleAdapter | None = None,
    pr_review_driver: NaysayerPrReviewDriver | None = None,
    stop_slot: ConductorStopSlot | None = None,
    launches_same_head: int = 0,
    launch_head_msg_id: str | None = None,
    retry_of: RetryOf | None = None,
    run_phase: RunPhase | None = None,
    gate_only: bool = False,
    summon_owner_project: str | None = None,
    resume_notice: ResumeNotice | None = None,
) -> Stage3Conductor:
    """Assemble the NEXT-driven conductor from settings (conductor-mode composition root).

    Reuses :func:`_build_dispatcher` (same registry→dispatcher core as the watcher loop) and wires a
    :class:`~spirrow_mindwire.conductor.core.Conductor` over the single
    ``[conductor].task_thread_id`` thread. The conductor's ``project`` / ``repo_dir`` / adapters
    come from ``[loop]``; the conductor-specific ``task_thread_id`` / ``roster`` /
    ``naysayer_identity`` / ``max_rounds`` come from ``[conductor]``.

    Raises ``SystemExit`` (daemon-startup config error, like ``build_loop``'s ``repo_dir`` guard)
    if a required ``[conductor]`` field is unset, or if ``naysayer_identity`` does not map to the
    naysayer role in ``roster`` (the :class:`Conductor` ctor's fail-loud invariant, Tier B msg-529,
    surfaced here as a friendly startup error rather than a raw ``ValueError``).
    """
    loop_cfg = settings.loop
    cond_cfg = settings.conductor
    if not cond_cfg.task_thread_id.strip():
        raise SystemExit(
            "conductor.task_thread_id is not configured: set [conductor].task_thread_id (the "
            "single design thread the conductor drives) in mindwire.toml or "
            "MINDWIRE_CONDUCTOR__TASK_THREAD_ID"
        )
    if not cond_cfg.roster:
        raise SystemExit(
            "conductor.roster is empty: set [conductor].roster (the chatroom identity→role map, "
            'e.g. Bohr = "proposer") so the conductor can resolve each NEXT: participant'
        )
    if not cond_cfg.naysayer_identity.strip():
        raise SystemExit(
            "conductor.naysayer_identity is not configured: set [conductor].naysayer_identity (the "
            "roster persona that fills the independent naysayer slot) so Obj2 forced consultation "
            "can recognise a naysayer turn"
        )

    # Whether this launch ran the turn-isolation check itself: only then did
    # ``resolve_implementer_turn_launch`` pass for a set ``[turn.isolation] user`` (it raises
    # otherwise), and only then may the session board keep its token on disk (v2 Obj-1-1).
    isolation_checked = implementer is None and bool(settings.turn.isolation.user)
    mcp, registry, dispatcher = _build_dispatcher(
        settings,
        mcp=mcp,
        proposer=proposer,
        implementer=implementer,
        naysayer=naysayer,
        roster=dict(cond_cfg.roster),
    )
    if pr_review_driver is None:
        pr_review_driver = build_pr_review_driver(
            settings.naysayer_gating,
            outbox_path=review_outbox_path(settings),
            attach=attach_settings_from(settings),
        )
    # PR-gate (PR-2b-2): the conductor fires the Tier B independent naysayer review synchronously on
    # a ``NEXT: pr-review <ref>`` via this orchestrator (the same one build_loop wires for the
    # watcher path) — driver-化 unify, ADR-19 N-1; no parallel watcher is added.
    orchestrator = PrReviewOrchestrator(
        mcp, driver=pr_review_driver, design_conditions=_design_conditions_policy(settings)
    )
    thread_ref = _thread_ref(loop_cfg.project, cond_cfg.task_thread_id)
    # Tier-C Decider (T-decider-conductor-hook step 2): ``None`` unless backend=lexora and
    # [decider.tierc].mode is on. A half-configured enablement is a startup error, not a silent off.
    dec_cfg = settings.decider
    try:
        decider = build_decider(
            config_backend=dec_cfg.backend,
            tierc_mode=dec_cfg.tierc.mode,
            thresholds=TierCThresholds(
                genuine_min=dec_cfg.thresholds.tierc_genuine_min,
                genuine_max=dec_cfg.thresholds.tierc_genuine_max,
                spurious_min=dec_cfg.thresholds.tierc_spurious_min,
            ),
            # tierc-v2: the six articles come from spirrow-docs main (Magickit → clone →
            # clone-stale, T-tierc-rules-source-in-spirrow-docs msg-11809 §3) and are re-read for
            # every judgement. A missing clone or no valid version refuses startup through the
            # ValueError below (§3-4).
            questions=dec_cfg.tierc.questions,
            rules_source=TierCRulesSource(
                clone=resolve_tierc_docs_clone(settings),
                docs_path=dec_cfg.tierc.source.docs_path,
                fetch_min_interval_s=dec_cfg.tierc.source.fetch_min_interval_s,
                magickit=magickit_mcp_fetcher(),
            ),
            # msg-4631 / 4633 / 5130: the loaded bytes are saved by sha256; never refuses startup.
            snapshot_dir=resolve_tierc_rules_snapshot_dir(settings),
            v2_thresholds=TierCV2Thresholds(
                ask_min=dec_cfg.thresholds.tierc_v2_ask_min,
                not_ask_max=dec_cfg.thresholds.tierc_v2_not_ask_max,
            ),
        )
    except ValueError as exc:
        raise SystemExit(f"decider misconfigured ([decider] in mindwire.toml): {exc}") from exc
    # §5 (msg-11809): the local rules file is retired. Say once that it is not read, so nobody
    # edits it believing it is live.
    retired = settings.paths.config_dir / TIERC_RULES_FILENAME
    if retired.exists():
        logger.info(
            "decider: %s is not read (the six articles come from spirrow-docs main)", retired
        )
    # One INFO line each, on every start, whatever the value (DECIDED 2e-1b, the msg-4748
    # recurrence fix): the Decider sat at backend=off for days with nothing in the log to say so.
    # ``built`` is whether a Decider object exists — the only fact the hook acts on.
    if dec_cfg.tierc.mode == "bounce" and settings.tierc_gate.mode != "enforce":
        logger.warning(
            'decider: tierc=bounce has no effect without [tierc_gate] mode = "enforce" '
            "(the Jev bounce shares the gate's RETRY store); bouncing nothing, annotating only"
        )
    # DECIDED 2e-2: the digest's Jev line. Written under annotate / bounce only; ``None`` = none.
    tierc_annotations_path = (
        resolve_tierc_annotations_path(settings)
        if decider is not None and dec_cfg.tierc.mode in ANNOTATING_TIERC_MODES
        else None
    )
    logger.info(
        "decider: backend=%s tierc=%s questions=%s built=%s",
        resolve_decider_backend(dec_cfg.backend),
        dec_cfg.tierc.mode,
        dec_cfg.tierc.questions,
        "yes" if decider is not None else "no",
    )
    tierc_gate: TierCGate | None = None
    if settings.tierc_gate.mode == "enforce":
        tierc_gate = TierCGate(log_path=resolve_tier_c_decisions_log_path(settings))
        logger.info("tierc_gate: enforce (log=%s)", tierc_gate.log_path)
    else:
        logger.info("tierc_gate: off")
    # Summon: the owning project is in scope only when it is not this thread's own project.
    owner_project = (
        summon_owner_project.strip()
        if summon_owner_project and summon_owner_project.strip() != loop_cfg.project
        else None
    )
    # One per-call source serves the gate resume as both its ReviewSource and its PrHeadSource.
    resume_reads = _PerCallGateResumeSource()
    try:
        conductor = Conductor(
            mcp=mcp,
            dispatcher=dispatcher,
            # T-implementer-self-continuation condition 4: clean tree AND nothing unpushed, judged
            # by the same guard the dispatcher runs before every dispatch.
            continuation_clone_check=(
                _continuation_clone_check(dispatcher) if loop_cfg.slots_root is None else None
            ),
            # A4 (msg-9400 §3): slot mode decides from the ledger and the lease file.
            slot_continuation_check=_slot_continuation_check(settings, thread_ref),
            # PR-2 (Bohr msg-7971 §1 / msg-7973): the per-project cap ([conductor].continue_cap,
            # default 3 when this project has no key) and the D-3 continuation ledger.
            continue_cap=_resolve_continue_cap(cond_cfg.continue_cap_for(loop_cfg.project)),
            continuation_ledger_path=resolve_continuation_ledger_path(settings),
            # T-dirty-clone-wip-retreat-and-silent-stall-alerts PR-1b: where the last retreat of
            # this thread's clone put the WIP, shown to the run's first implementer turn.
            clone_retreat_log_path=resolve_clone_retreat_log_path(settings),
            # T-thread-relations-unused-so-parallel-rule-cannot-be-checked D-2: per-tick index of
            # observed cross-thread references, shown to every dispatched turn of this thread.
            references_index_path=resolve_thread_references_index_path(settings),
            # T-discretion-precedents-inject-into-role-turns D-1: read per dispatched turn. PR-4
            # D4-1/D4-4: magickit's ``precedents_active`` over the daemon's own client only when
            # MINDWIRE_PRECEDENTS_FETCH=on; otherwise NoPrecedentSource (a ``no_source`` log row
            # and marker on every turn, so the absence is recorded).
            precedents_injector=PrecedentsInjector(
                precedents_source(mcp), settings.paths.data_dir / "state"
            ),
            # T-naysayer-conditional-proceed-on-small-fixmin (PR 2): the naysayer is offered the
            # conditional exit only while this project's setting is ``issuing``; every other state
            # (absent, ``verify_only``, unknown) offers nothing (msg-7960 Obj-5-1).
            conditional_proceed_notice=_conditional_proceed_notice(settings, loop_cfg.project),
            # T-conductor-pushes-ownership-evidence B5: one pusher per conductor run, so its
            # stop-after-first-failure state never outlives the run; None when not configured.
            ownership_pusher=routing_pusher_from_env(settings.paths.config_dir / "sweep.json"),
            thread_ref=thread_ref,
            roster=dict(cond_cfg.roster),
            naysayer_identity=cond_cfg.naysayer_identity,
            human_identity=cond_cfg.human_identity,
            tier_c_recorders=tuple(cond_cfg.tier_c_recorders),
            max_rounds=cond_cfg.max_rounds,
            force_naysayer_only_on_explicit_human=cond_cfg.force_naysayer_only_on_explicit_human,
            # ADR-2026-09-14-21: merged over the shipped default inside the Conductor, so an
            # empty config block is the ADR's behaviour rather than "spawn anything named".
            identity_embodiment=dict(cond_cfg.identity_embodiment),
            orchestrator=orchestrator,
            # Per-project loop control (Part C). Keyed on ``[loop].project`` — the same key the
            # sweep rewrites per candidate — so one daemon invocation controls exactly the project
            # it was pointed at. Wired unconditionally and with no disable knob: a switch that
            # turned the stop control off would be a way to make the loop unstoppable from the
            # dashboard while still looking configured.
            control=LoopControlReader(mcp, project=loop_cfg.project),
            # Pre-gate CI-wait admission (design v0.3.1 §5.2A, residual RES-WIRING). Wired
            # unconditionally, for the same reason ``control`` is: a knob that turned admission
            # off would restore exactly the behaviour the residual exists to end, and there is
            # already a structural off-switch that does not need a flag — an unreadable rollup
            # degrades to the pre-wiring path (fire the gate) inside ``Conductor._admit``.
            rollup_source=_PerCallCheckRollupSource(),
            # Gate resume (T-sweep-starves-deep-candidates, Bohr msg-6316 / msg-6318): what
            # checks an RC relay left at the head against GitHub before the implementer is
            # resumed from it. Wired unconditionally like the rollup; an unreadable answer is
            # UNAVAILABLE (retry next tick), never VERIFIED.
            review_source=resume_reads,
            # The RC resume's PR-head read (REST ``GET /pulls/{n}``), the same per-call source
            # and token as the reviews (T-gate-resume-private-repo-pat-forbidden-stalls, Bohr
            # msg-7563 修正 1): a fine-grained PAT cannot read the rollup's GraphQL contexts on
            # a private repo, so the RC resume no longer reads the rollup at all.
            head_source=resume_reads,
            # The MERGE resume's PR + CI read (T-guard-i-blocks-post-merge-readonly-checks, Bohr
            # msg-11390 案 A): the same per-call source and token as the reviews and the head.
            merge_source=resume_reads,
            # Settled-PR check (Bohr msg-7560 v0.4 (b)): a ``NEXT: pr-review`` on a PR GitHub
            # already reports merged / closed posts that fact instead of re-gating. Wired
            # unconditionally; an unreadable state keeps the pre-change path. No token argument on
            # purpose, exactly as ``rollup_source`` above: each read resolves
            # :func:`naysayer_github_token` at call time (tests/test_loop_runner.py pins both).
            pr_state_source=_PerCallPrStateSource(),
            # T-gate-fires-on-pr-open (msg-8030 §1): the PR's project for an unqualified
            # ``Closes-thread:``, from the ``clones`` of the same ``<data_dir>/config/sweep.json``
            # the sweep wrapper hands to 1b and 1c. Read at call time, only on a settled PR.
            repo_projects=functools.partial(
                load_repo_project_map, settings.paths.config_dir / "sweep.json"
            ),
            review_login=settings.naysayer_gating.review_login,
            decider=decider,
            tierc_annotations_path=tierc_annotations_path,
            # Adapter-error side channel (T-successful-turn-quarantined-on-sdk-lifecycle-failure,
            # Bohr msg-4440 D-1''): read by ``main`` to print the single ``conductor stopped:``
            # line when a dispatch raised. ``None`` = no reader (tests, library callers).
            stop_slot=stop_slot,
            # T42 stall watchdog input from the sweep (see :mod:`.conductor.stall`).
            launches_same_head=launches_same_head,
            launch_head_msg_id=launch_head_msg_id,
            # T-retry-once-before-quarantine D-4: the failed launch this run re-fires (``None`` =
            # not a retry). See :mod:`.conductor.retry_notice`.
            retry_of=retry_of,
            # Tier-C admission gate, enforced (DECIDED 2e-1b); ``None`` under mode="off".
            tierc_gate=tierc_gate,
            # T-question-etiquette-obligations-and-jev step 2 (msg-14360): the setting and the deps
            # factory. Production inference is not wired (see build_etiquette_deps_factory), so the
            # factory returns ``None`` and a non-off mode stops at D-3b row 3, delivery kept.
            etiquette_mode=dec_cfg.tierc.etiquette,
            etiquette_deps=(
                build_etiquette_deps_factory(settings) if dec_cfg.tierc.etiquette != "off" else None
            ),
            # §2.6 decision log extraction (T-tier-c-admission-gate U4a): always wired, in every
            # [tierc_gate] mode — it records proposer / implementer choices, not gate decisions.
            decisions_log_path=resolve_tier_c_decisions_log_path(settings),
            # Wall-clock budget (msg-5498 W-1): the phase the run_timeout event reports.
            run_phase=run_phase,
            # Stage S turn ledger (T-secretary-guard-carveout msg-13432 §1 / msg-13435 §1): one
            # epoch per conductor process; a role turn whose launch_attempt is not saved stops
            # the run on ``ledger_yield``. No off switch (msg-13432 Obj-16-1).
            turn_ledger=(
                turn_ledger := TurnLedger(settings.paths.data_dir / "state" / TURN_LEDGER_FILENAME)
            ),
            # Stage S stop ledger (msg-13483 / msg-13522): one R-stop row per stop, paired with
            # the same turn ledger for its end boundary. Observation only.
            stop_ledger=StopLedger(
                turn_ledger, settings.paths.data_dir / "state" / STOP_LEDGER_FILENAME
            ),
            # Gate-only slice (T-sweep-starves-deep-candidates PR-B, msg-6313 §1'): ``--gate-only``
            # from the sweep's gate-lane launch. ``False`` for a hand run and a role-lane launch.
            gate_only=gate_only,
            # Summon (T-human-call-priority-interrupt PR-2, v1.6 §4): the owning project's
            # Summon is read only when the sweep named a project other than this one.
            summon_owner_project=owner_project,
            summon_owner_control=(
                LoopControlReader(mcp, project=owner_project) if owner_project else None
            ),
            resume_notice=resume_notice,
            # Duplicate-dispatch detection (design v8, T-duplicate-dispatch-onto-one-thread-has-
            # no-detector): implementer sessions are declared on Conclair's session board through
            # magickit's MCP tools before spawn. Keyed on this thread's own project.
            session_board=build_session_board(
                settings, mcp, project=thread_ref.project_id, isolation_checked=isolation_checked
            ),
            # T48 identity exclusive claim (design v6, msg-13874): built only when
            # ``[conductor] identity_claim_enabled`` is set; ``None`` keeps the pre-T48 spawn.
            identity_claim_gate=build_identity_claim_gate(settings, mcp),
        )
    except ValueError as exc:
        raise SystemExit(f"conductor misconfigured ([conductor] in mindwire.toml): {exc}") from exc
    return Stage3Conductor(mcp=mcp, registry=registry, dispatcher=dispatcher, conductor=conductor)


def build_identity_claim_gate(
    settings: MindwireSettings, mcp: McpToolCaller
) -> IdentityClaimGate | None:
    """The T48 identity claim gate. Always ``None`` for now (design v6, msg-13874).

    Gate #759 objections 1-3 and 5 (fix_cut): lost-answer recovery, heartbeat tracking, the
    held-claim notices and per-dispatch executor attribution are not wired into the conductor
    yet, so the switch cannot enable the gate in production: with it on, a warning is logged and
    no claim tool is ever called. Pinned by
    ``tests/test_identity_claim_gate.py::test_loop_builds_no_gate_regardless_of_switch``.
    """
    if settings.conductor.identity_claim_enabled:
        logger.warning(
            "identity_claim_enabled is set, but the conductor wiring is incomplete; "
            "identity claims stay off"
        )
    return None


#: The stdout prefix of one duplicate holder a person should look at (D-4). The sweep turns each
#: line into an operator notification, once per holder (deploy/run-conductor-scheduled.ps1).
SESSION_BOARD_HOLDER_PREFIX = "MINDWIRE_SESSION_BOARD_HOLDER "


def print_holder_notice(notice: HolderNotice) -> None:
    """Producer declaration (OBL-CHATROOM-PRODUCER-READER-SURFACE): nothing here posts to a
    chatroom thread. The reader is the operator; the surface is the sweep's Discord notice built
    from this stdout line (fallback surface (1), the tick's own output). No token is in it."""
    print(SESSION_BOARD_HOLDER_PREFIX + json.dumps(notice.to_json(), sort_keys=True), flush=True)


#: The stdout prefix of one claimed row a run could not end (T-session-board-rows-leak-without-
#: host-crash D-2). The sweep turns each line into an operator notification whatever the exit
#: code of the run (deploy/run-conductor-scheduled.ps1, Get-SessionBoardRowOpenNotices).
SESSION_BOARD_ROW_OPEN_PREFIX = "MINDWIRE_SESSION_BOARD_ROW_OPEN "


def print_row_open_notice(notice: RowOpenNotice) -> None:
    """Producer declaration (OBL-CHATROOM-PRODUCER-READER-SURFACE): nothing here posts to a
    chatroom thread. The reader is the operator; the surface is the sweep's Discord notice built
    from this stdout line (fallback surface (1), the tick's own output). No token is in it
    (tests/test_conductor_session_board_wiring.py::test_row_open_notice_has_no_token)."""
    print(SESSION_BOARD_ROW_OPEN_PREFIX + json.dumps(notice.to_json(), sort_keys=True), flush=True)


def build_session_board(
    settings: MindwireSettings,
    mcp: McpToolCaller,
    *,
    project: str,
    isolation_checked: bool,
    environ: Mapping[str, str] | None = None,
) -> SessionBoard:
    """The conductor's session board (design v8; claim records per T-session-board-row-orphaned-
    by-host-crash v3).

    The claim record store — the row's private token on disk — is wired only when
    ``isolation_checked``: ``[turn.isolation] user`` is set and this launch's check passed, so the
    turn runs as another account that the store's owner-only access shuts out (v2 Obj-1-1). Any
    other host keeps the token in memory, as before. Pinned by
    ``tests/test_session_board_loop_wiring.py::test_store_only_when_isolation_checked``.
    """
    env = os.environ if environ is None else environ
    state_root = settings.paths.data_dir / "state"
    # Best effort, so the claim line's strict resolver finds the run's own state dir on the
    # first claim of a fresh data_dir with no store (ruling msg-12198 (ii)). On failure the
    # line says ``state_root=-`` and recovery fails ``no_lease`` closed; the board is unchanged.
    with suppress(OSError):
        state_root.mkdir(parents=True, exist_ok=True)
    store = ClaimStore(state_root) if isolation_checked else None
    repo_dir = settings.loop.repo_dir
    return SessionBoard(
        mcp,
        project=project,
        claim_store=store,
        # Logged on every claim line, store or not (v3 Obj-2-2): the run's own lease store.
        state_root=str(state_root),
        turn_id=(env.get(ENV_SLOT_TURN_ID) or "").strip() or None,
        repo_dir=str(repo_dir) if repo_dir is not None else None,
        holder_sink=print_holder_notice,
        row_open_sink=print_row_open_notice,
    )


def format_adapter_error_stop_line(snapshot: ConductorStopSnapshot) -> str:
    """Render the single ``conductor stopped:`` line for an adapter error (Bohr msg-4440 D-2').

    Same field order as :meth:`Conductor._stop` so the wrapper's ``Get-ConductorVerdict`` reads it
    with the regexes it already has, plus a trailing ``error_code=`` (never empty — see
    :func:`~spirrow_mindwire.conductor.core.adapter_error_code`). ``last_msg=None`` mirrors
    ``_stop``'s rendering of a missing id, which the wrapper already parses as absence.
    """
    return (
        f"conductor stopped: reason={StopReason.ADAPTER_ERROR.value} rounds={snapshot.rounds} "
        f"forced_naysayer={snapshot.forced} forced_naysayer_saveable={snapshot.forced_saveable} "
        f"last_msg={snapshot.last_msg_id} error_code={snapshot.error_code}"
        + (" resume_notice=delivered" if snapshot.resume_notice_delivered else "")
    )


def _implementer_reserve_s() -> float:
    """What an implementer turn needs left to start: its turn timeout + ``YIELD_MARGIN_S``."""
    return implementer_turn_timeout_s() + YIELD_MARGIN_S


def _other_reserve_s() -> float:
    """What a proposer / naysayer / PR-gate turn needs left to start (msg-9833 D1)."""
    return NON_IMPLEMENTER_RESERVE_S


async def run_conductor(
    settings: MindwireSettings,
    *,
    stop_slot: ConductorStopSlot | None = None,
    mcp: McpToolCaller | None = None,
    launches_same_head: int = 0,
    launch_head_msg_id: str | None = None,
    retry_of: RetryOf | None = None,
    gate_only: bool = False,
    summon_owner_project: str | None = None,
    resume_notice: ResumeNotice | None = None,
) -> ConductorOutcome:
    """Build the conductor, drive the task thread once to a stop condition, and tear it down.

    Like :func:`run_loop`, runs the composition-root preflight
    (:func:`_preflight`) before the conductor is built — the P0/P1/P2 premise
    has to hold before any adapter session opens.

    The conductor's :meth:`~spirrow_mindwire.conductor.core.Conductor.run` is itself the serial poll
    loop (it re-reads the thread each turn); it returns when a D-4 stop condition is reached
    (``NEXT: human`` Tier-C decision point / ``NEXT: none`` settled / a malformed handoff or
    no-progress human fallback / the round cap). This entry therefore drives one design thread to
    its stop and exits — re-arming after the human responds is an operator / follow-up concern. The
    spawned adapter sessions are closed in ``finally`` so SDK subprocesses don't leak on shutdown.

    T44 fail-closed resolution (T-silent-stops-need-a-generic-watchdog-and-a-loud-stand-down,
    Bohr msg-4569): before the preflight and before any adapter is built, project → thread →
    repo_dir are resolved by :func:`~spirrow_mindwire.conductor.stand_down.resolve_launch`. An
    unresolved project / thread raises :class:`~spirrow_mindwire.conductor.stand_down.
    StandDownError` (exit 3 → wrapper quarantine). An unresolved repo_dir in a resolved thread is
    posted there ending ``NEXT: human`` and the run returns a HUMAN stop (exit 0). Nothing is
    spawned on either path. ``mcp`` is injectable for tests; the same client is handed to
    :func:`build_conductor` so resolution and the run read the chatroom through one transport.

    T42 stall watchdog: ``launches_same_head`` / ``launch_head_msg_id`` are the sweep's count of
    consecutive launches on one head and that head (``--launches-same-head`` /
    ``--launch-head-msg-id``). They are handed to the Conductor unchanged; the defaults never stall.

    T-retry-once-before-quarantine D-4: ``retry_of`` is the parsed ``--retry-of`` value, the failed
    launch this run re-fires. Handed to the Conductor unchanged; ``None`` changes no prompt.

    T-sweep-starves-deep-candidates PR-B: ``gate_only`` is ``--gate-only``, passed by the sweep on
    gate-lane launches only. The Conductor then stops (``slice_end``) right before spawning the
    implementer on an RC relay / R4 ci-route, leaving that post for the role lane.

    Wall-clock budget (msg-5496 / msg-5498 W-1): everything above runs inside
    :func:`~spirrow_mindwire.conductor.run_budget.run_with_budget`, bounded by
    ``[conductor].run_budget_s``. On expiry the ``conductor.run_timeout`` line is written, the run
    is cancelled, and a stop notice is posted (exit 0) or, if it cannot be posted within
    ``RELAY_POST_BUDGET_S``, :class:`~spirrow_mindwire.conductor.run_budget.RunTimeoutError` is
    raised (exit 5). The budgets are checked first, before anything is read or spawned.

    T-run-budget-exhausted-by-chain-dispatches-new-turn (Bohr msg-9833 / msg-9835 / msg-9837,
    endorsed by Einstein msg-9838): the implementer's reserve (its turn timeout +
    ``YIELD_MARGIN_S``) is checked against the budget at startup and handed to the Conductor,
    which refuses to start a turn the budget cannot hold (``budget_yield``). Every chatroom post
    of the run goes through :class:`~spirrow_mindwire.conductor.run_budget.PostPhaseMcp`, so the
    phase at the deadline says whether a post was in flight. A deadline that hits an
    ``AUTO_RESUME_PHASES`` phase posts nothing and stops on ``budget_cut`` (exit 0): the head has
    not moved and the next tick re-runs it, bounded by the T42 stall watchdog.
    """
    cond_cfg = settings.conductor
    implementer_reserve_s = _implementer_reserve_s()
    other_reserve_s = _other_reserve_s()
    with _config_refusal():
        validate_budgets(
            run_budget_s=cond_cfg.run_budget_s,
            run_hard_budget_s=cond_cfg.run_hard_budget_s,
            implementer_reserve_s=implementer_reserve_s,
            other_reserve_s=other_reserve_s,
        )
    if mcp is None:
        mcp = StreamableHttpChatroomMcp()  # MINDWIRE_MAGICKIT_MCP_URL or default
    run_phase = RunPhase()
    run_phase.implementer_reserve_s = implementer_reserve_s
    run_phase.other_reserve_s = other_reserve_s
    project = settings.loop.project
    thread_id = cond_cfg.task_thread_id
    chatroom = PostPhaseMcp(mcp, run_phase)
    # The usage send pass's deadline is the run's own (PR #736 gate round 1, Obj-1-1).
    run_started = time.monotonic()

    async def _body() -> ConductorOutcome:
        outcome = await _run_conductor_once(
            settings,
            mcp=chatroom,
            stop_slot=stop_slot,
            launches_same_head=launches_same_head,
            launch_head_msg_id=launch_head_msg_id,
            retry_of=retry_of,
            run_phase=run_phase,
            gate_only=gate_only,
            summon_owner_project=summon_owner_project,
            resume_notice=resume_notice,
        )
        await send_precedent_usages(
            settings.paths.data_dir / "state",
            deadline=run_started + cond_cfg.run_budget_s,
        )
        return outcome

    outcome, timed_out = await run_with_budget(
        _body,
        budget_s=cond_cfg.run_budget_s,
        run_phase=run_phase,
        project=project,
        thread=thread_id,
    )
    if timed_out is None:
        assert outcome is not None
        return outcome
    if timed_out.fields.get("auto_resume"):
        # D3'' (msg-9837): cut off where nothing outside was written and no post was in flight.
        # Post nothing: the head is unchanged and the next tick re-runs it. Not terminal and not
        # notified (StopReason.ps1); the bound is the T42 stall watchdog on the unchanged head.
        cut = ConductorOutcome(
            rounds=run_phase.rounds_started,
            stop_reason=StopReason.BUDGET_CUT,
            last_msg_id=None,
            forced_naysayer_turns=0,
        )
        logger.info(
            "conductor stopped: reason=%s rounds=%d forced_naysayer=0 "
            "forced_naysayer_saveable=0 last_msg=None",
            cut.stop_reason.value,
            cut.rounds,
        )
        return cut
    # The ``conductor.run_timeout`` line is already in the log (run_with_budget wrote it at the
    # deadline). Producer declaration: see ``post_run_timeout_notice`` — reader = the thread's
    # human; fallback = disposition (3), exit 5 via RunTimeoutError.
    posted = await post_run_timeout_notice(
        mcp,
        project=project,
        thread_id=thread_id,
        event=timed_out,
        author=CONDUCTOR_RELAY_AUTHOR,
        turns=tuple(run_phase.turns),
    )
    # Same ``conductor stopped:`` line shape as ``Conductor._stop``; HUMAN for the same reason the
    # spawn-timeout give-up uses it (a person has to act; Stage 1 SKIPs the ``NEXT: human`` head).
    # ``rounds`` counts the round that was cut off: see ``RunPhase.rounds_started``.
    stopped = ConductorOutcome(
        rounds=run_phase.rounds_started,
        stop_reason=StopReason.HUMAN,
        last_msg_id=posted,
        forced_naysayer_turns=0,
    )
    logger.info(
        "conductor stopped: reason=%s rounds=%d forced_naysayer=0 "
        "forced_naysayer_saveable=0 last_msg=%s",
        stopped.stop_reason.value,
        stopped.rounds,
        posted,
    )
    return stopped


async def _run_conductor_once(
    settings: MindwireSettings,
    *,
    mcp: McpToolCaller,
    stop_slot: ConductorStopSlot | None,
    launches_same_head: int,
    launch_head_msg_id: str | None,
    retry_of: RetryOf | None,
    run_phase: RunPhase,
    gate_only: bool = False,
    summon_owner_project: str | None = None,
    resume_notice: ResumeNotice | None = None,
) -> ConductorOutcome:
    """The body :func:`run_conductor` bounds: resolve, preflight, build, run, tear down."""
    project = settings.loop.project
    thread_id = settings.conductor.task_thread_id
    with run_phase.enter("launch.resolve"):
        resolution = await resolve_launch(
            mcp=mcp,
            project=project,
            thread_id=thread_id,
            repo_dir=settings.loop.repo_dir,
        )
    if resolution.stand_down is not None:
        posted = await post_stand_down_notice(
            mcp, project=project, thread_id=thread_id, event=resolution.stand_down
        )
        # Same ``conductor stopped:`` line shape as ``Conductor._stop`` so the wrapper's
        # ``Get-ConductorVerdict`` parses it with no change. HUMAN (not a new reason) for the same
        # reason the spawn-unavailable stop uses it: the operator's notification set is keyed on
        # the reason string, and this IS a stop that waits on a person.
        outcome = ConductorOutcome(
            rounds=0,
            stop_reason=StopReason.HUMAN,
            last_msg_id=posted,
            forced_naysayer_turns=0,
        )
        logger.info(
            "conductor stopped: reason=%s rounds=0 forced_naysayer=0 "
            "forced_naysayer_saveable=0 last_msg=%s",
            outcome.stop_reason.value,
            posted,
        )
        return outcome
    _preflight(settings.loop)
    with _config_refusal():
        cond = build_conductor(
            settings,
            mcp=mcp,
            stop_slot=stop_slot,
            launches_same_head=launches_same_head,
            launch_head_msg_id=launch_head_msg_id,
            retry_of=retry_of,
            run_phase=run_phase,
            gate_only=gate_only,
            summon_owner_project=summon_owner_project,
            resume_notice=resume_notice,
        )
    logger.info(
        "conductor started: project=%s thread=%s roster=%d max_rounds=%d",
        settings.loop.project,
        settings.conductor.task_thread_id,
        len(settings.conductor.roster),
        settings.conductor.max_rounds,
    )
    try:
        outcome = await cond.run()
        logger.info(
            "conductor finished: stop_reason=%s rounds=%d forced_naysayer=%d "
            "forced_naysayer_saveable=%d last_msg=%s",
            outcome.stop_reason.value,
            outcome.rounds,
            outcome.forced_naysayer_turns,
            outcome.forced_naysayer_turns_saveable,
            outcome.last_msg_id,
        )
        return outcome
    finally:
        with run_phase.enter("teardown"):
            await cond.aclose()


@contextmanager
def _config_refusal() -> Iterator[None]:
    """Turn a daemon-configuration ``SystemExit(<message>)`` into a ``config`` refusal.

    T-preflight-failure-counts-toward-stall D-2' inventory: ``validate_budgets`` and
    ``build_conductor`` (with ``_build_dispatcher`` under it) fail closed with ``SystemExit`` and a
    message, before any role is spawned. That used to end the run with exit 1, which the sweep
    counts as a launch and as a thread failure. Only a ``SystemExit`` whose code is a message is
    converted (an int code is a deliberate exit and passes through), and a :class:`PreflightError`
    passes through untouched. Any other exception keeps the generic exit-1 path: an unknown failure
    stays "unknown -> quarantine" (the sweep's front-compat rule).
    """
    try:
        yield
    except PreflightError:
        raise
    except SystemExit as exc:
        if isinstance(exc.code, str):
            raise PreflightError(exc.code, check="config") from exc
        raise


def _preflight(cfg: Stage3LoopConfig) -> None:
    """Run the P0/P1/P2 composition-root preflight — fail-closed on any failure.

    Called from :func:`run_loop` / :func:`run_conductor` before any adapter is
    built. The invariants it enforces (see :mod:`spirrow_mindwire.preflight` for
    the design write-up):

    * **P0** — ``repo_dir`` must not be the daemon's own checkout.
    * **P2** — every remote URL in ``repo_dir`` must be under
      ``https://github.com/SpirrowGames/``.
    * **P1** — the default branch of each such repo must have the three
      server-side rules (``deletion`` / ``non_fast_forward`` / ``pull_request``)
      AND ``current_user_can_bypass == 'never'`` for the loop's identity.

    Deliberately NOT called from :func:`build_loop` / :func:`build_conductor`,
    so tests can compose the loop without a live GitHub API — the preflight
    fires only on the ``run_*`` production path. Configuration errors that
    ``build_*`` already raises as ``SystemExit`` (``loop.repo_dir`` missing,
    conductor knobs missing) come first because they precede any preflight
    concern; a repo_dir the operator did not set has nothing for P0/P2 to
    check against.
    """
    if cfg.repo_dir is None:
        # `_build_dispatcher` raises SystemExit for this case with a fuller
        # message; here we defer to it so the operator sees one preflight
        # failure per issue rather than two overlapping ones.
        return
    try:
        repos = preflight_gate(Path(cfg.repo_dir))
        # P4 (T-enforce-develop-branch-flow-all-repos D2): develop exists on the remote (an
        # ls-remote probe, then an explicit tracking fetch), the default branch is main, and no
        # ruleset names develop. Same exits as P0-P3.
        preflight_develop_flow(Path(cfg.repo_dir))
    except (PreflightError, PreflightDeferredError):
        # PreflightDeferredError: transiently unconfirmed, not a failure of the thread —
        # ``main`` maps it to exit PREFLIGHT_DEFERRED_EXIT_CODE (the role is still not started).
        raise
    except Exception as exc:
        # Any unexpected exception at this layer is itself a fail-closed event —
        # the preflight either passes cleanly or halts the daemon.
        raise PreflightError(
            f"preflight raised an unexpected exception (fail-closed by design): {exc}",
            check="unexpected",
        ) from exc
    # Design v2 D-5b: the sweep ends a repo's preflight-deferral episode on this row, whatever
    # the run's exit code (a role failing AFTER a passing preflight still proves the API answered).
    emit_preflight_ok(repos)


def _ensure_utf8_runtime() -> None:
    """Make the daemon UTF-8-safe (T39).

    The implementer / naysayer adapters already force UTF-8 in their CLI subprocesses (T37 #2), but
    the daemon *parent* process's own stdout / stderr default to the OS code page — cp932 on JP
    Windows — which raises ``UnicodeEncodeError`` on em-dash / 日本語 in logged reply content. We
    reconfigure the parent streams to UTF-8 and export ``PYTHONUTF8`` / ``PYTHONIOENCODING`` so any
    process the daemon spawns inherits UTF-8 too.

    The interpreter's own UTF-8 *mode* can only be set before startup, so the production service
    launches the daemon with ``PYTHONUTF8=1`` (ADR-18 deploy); this is the in-code defensive floor
    so a bare ``mindwire-loop`` invocation does not crash on non-ASCII before that wrapper exists.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            with suppress(Exception):  # a redirected / non-text stream may not support it
                reconfigure(encoding="utf-8")
    # Propagate to children (setdefault: respect an explicit operator override).
    os.environ.setdefault("PYTHONUTF8", "1")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")


# The stdout sentinel the PS wrapper looks for to locate the environment-terminal
# payload row. Kept as a module constant so tests can assert on the exact bytes and
# the PS parser can be pinned against the same string (T-gate-review-submit-failure-
# handling DESIGN v3 §3, msg-1988). Any change here must land alongside the matching
# regex update in :file:`deploy/run-conductor-scheduled.ps1` (PR-C).
_ENV_TERMINAL_PAYLOAD_PREFIX = "MINDWIRE_ENV_TERMINAL_PAYLOAD "


def _emit_environment_terminal_payload(exc: EnvironmentTerminalError) -> None:
    """Print the JSON payload row the PS wrapper parses for the alert dedup key.

    Shape: one line, prefix ``MINDWIRE_ENV_TERMINAL_PAYLOAD `` followed by a JSON
    object with ``scope`` / ``status_code`` / ``owner`` / ``repo`` / ``pr``. The PS
    parser is permitted to consume ONLY this row for its dedup key; the control
    flow decision (do-not-quarantine) rides on the exit code, never on this row
    (DESIGN v3 §3, msg-1987). If parsing fails on the PS side, the wrapper falls
    back to the global ``__github_credential__`` key and still fires the alert —
    a malformed row never swallows a critical environment notification (Einstein
    v3 condition 1, msg-1988).
    """
    import json  # local to avoid pulling json into hot-path imports of this module

    payload = {
        "scope": exc.scope.value,
        "status_code": exc.status_code,
        "owner": exc.pr.owner,
        "repo": exc.pr.repo,
        "pr": exc.pr.number,
    }
    sys.stdout.write(f"{_ENV_TERMINAL_PAYLOAD_PREFIX}{json.dumps(payload)}\n")
    sys.stdout.flush()


def main() -> None:
    """Entry point for the ``mindwire-loop`` console script.

    ``--mode watcher`` (default) runs the Phase 1 ``ChatroomWatcher`` auto-reply loop (msg-385
    Option A, PR #82). ``--mode conductor`` runs the NEXT-driven single-thread design conductor
    (Tier-C decide msg-523): the autonomous design path with no auto-reply watcher on it (Obj1). The
    default is left at ``watcher`` for backward compatibility; flipping the default / retiring the
    watcher auto-reply mode entirely is the remaining Obj1 decision (deferred — see PR body).
    """
    _ensure_utf8_runtime()
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser(
        prog="mindwire-loop",
        description="Spirrow MindWire Stage 3 autonomous-loop daemon.",
    )
    parser.add_argument(
        "--mode",
        choices=("watcher", "conductor"),
        default="watcher",
        help=(
            "watcher: Phase 1 auto-reply loop (default); "
            "conductor: NEXT-driven single-thread design conductor (msg-523)"
        ),
    )
    # T42 stall watchdog (conductor mode only). Written by the sweep from the head_skip record it
    # committed just before this launch; see :mod:`spirrow_mindwire.conductor.stall`. Absent =
    # 0 / None, which never stalls, so a hand-run ``mindwire-loop --mode conductor`` is unchanged.
    parser.add_argument(
        "--launches-same-head",
        type=int,
        default=0,
        help=(
            "conductor: consecutive launches the sweep has committed on the current head, "
            "counting this one (T42 stall watchdog)"
        ),
    )
    parser.add_argument(
        "--launch-head-msg-id",
        default=None,
        help="conductor: the head msg id --launches-same-head was counted on (T42)",
    )
    # T-retry-once-before-quarantine D-4. Written by the sweep only on the one automatic re-launch
    # after a first failure. Absent = not a retry, so a hand-run conductor is unchanged.
    parser.add_argument(
        "--retry-of",
        default=None,
        help=(
            "conductor: <error_code>@<first_failure_at> of the failed launch this run re-fires; "
            "roles in RETRY_NOTICE_ROLES get a check-before-acting notice on round 0"
        ),
    )
    # T-sweep-starves-deep-candidates PR-B (Bohr msg-6313 §1' / msg-6316). Written by the sweep on
    # gate-lane launches only. Absent = the run goes as far as it always did, so a hand-run
    # conductor and a role-lane launch are unchanged.
    # T-human-call-priority-interrupt PR-2 (Bohr msg-6755 v1.6 §4 / msg-6751 v1.4). Written by the
    # sweep only: the project owning the repository this candidate writes to, when it is not the
    # thread's own (its Summon is in scope too), and the resume notice of a thread that had yielded
    # to a Summon. Absent = own project only / not yielded, so a hand run is unchanged.
    parser.add_argument(
        "--summon-owner-project",
        default=None,
        help="conductor: the project owning this run's repository (its Summon is in scope too)",
    )
    parser.add_argument(
        "--resume-notice-summons",
        default=None,
        help="conductor: comma-separated Summon thread ids this thread had yielded to",
    )
    parser.add_argument(
        "--resume-notice-main-range",
        default=None,
        help="conductor: <a>..<b> — main when the thread first yielded, and at this launch",
    )
    parser.add_argument(
        "--gate-only",
        action="store_true",
        help=(
            "conductor: gate-lane run — stop (slice_end) before spawning the implementer on a "
            "REQUEST_CHANGES relay or R4 ci-route; the next tick resumes it in the role lane"
        ),
    )
    args = parser.parse_args()
    if args.mode == "conductor":
        # T-daemon-venv-editable-install-points-at-slot r14: the wrappers strip the venv-selecting
        # variables before starting the daemon (deploy/DaemonPython.ps1 Remove-DaemonVenvEnv). If
        # any survived, every agent turn this conductor spawns would inherit the daemon venv, so
        # refuse before anything is spawned: exit 13 (check=config), a launch the sweep reverts.
        leaks = daemon_venv_env_leaks()
        if leaks:
            refused = PreflightError(
                "the daemon venv is selectable from this process's environment "
                f"({', '.join(leaks)}); start the conductor through deploy/run-conductor.ps1",
                check="config",
            )
            emit_preflight_refused_payload(refused)
            logger.error(
                "preflight refused exit=%d check=config: %s",
                PREFLIGHT_REFUSED_EXIT_CODE,
                refused.detail,
            )
            sys.exit(PREFLIGHT_REFUSED_EXIT_CODE)
    try:
        settings = load_settings()
    except Exception as exc:
        if args.mode != "conductor":
            raise
        # D-2' inventory: an unreadable mindwire.toml ends the run before any role is spawned, so
        # the sweep must not count it as a launch (exit 13, check=config). Watcher mode keeps the
        # plain failure: it is not driven by the sweep's launch accounting.
        refused = PreflightError(
            f"mindwire settings could not be loaded: {type(exc).__name__}: {exc}", check="config"
        )
        emit_preflight_refused_payload(refused)
        logger.error("preflight refused exit=%d check=config: %s", PREFLIGHT_REFUSED_EXIT_CODE, exc)
        sys.exit(PREFLIGHT_REFUSED_EXIT_CODE)
    # Created OUTSIDE ``asyncio.run`` so the except blocks below can read it after the loop has
    # unwound (Bohr msg-4440 D-1''/D-2'). Only the conductor mode writes it.
    stop_slot = ConductorStopSlot()
    try:
        if args.mode == "conductor":
            asyncio.run(
                run_conductor(
                    settings,
                    stop_slot=stop_slot,
                    launches_same_head=args.launches_same_head,
                    launch_head_msg_id=args.launch_head_msg_id or None,
                    retry_of=parse_retry_of(args.retry_of),
                    gate_only=args.gate_only,
                    summon_owner_project=args.summon_owner_project or None,
                    resume_notice=parse_resume_notice(
                        args.resume_notice_summons, args.resume_notice_main_range
                    ),
                )
            )
        else:
            asyncio.run(run_loop(settings))
    except KeyboardInterrupt:
        logger.info("stage3 loop interrupted; shut down cleanly")
    except EnvironmentTerminalError as env_exc:
        # T-gate-review-submit-failure-handling DESIGN v3 §3: an environment-scoped
        # terminal (a dead PAT, or a repo whose access this credential does not have
        # while the same credential answers ``GET /user`` fine) is NOT a fault of
        # this thread. Signalling it as exit code 2 tells the PowerShell wrapper NOT
        # to quarantine the thread — instead the wrapper alerts on the fault-class
        # key (``__github_credential__`` / ``__github_permission__/<owner>/<repo>``)
        # and continues the sweep. PR-C teaches the PS wrapper to distinguish
        # exit=2 from exit=1; until PR-C lands, exit=2 falls into the same
        # ``$code -ne 0`` branch exit=1 uses (verified by Bohr msg-3276 against
        # ``deploy/run-conductor-scheduled.ps1``: line 3681 uses ``-ne 0``, not
        # ``-eq 1``, so this PR-A is an ops-behaviour no-op).
        #
        # The payload line is JSON-shaped and printed to stdout on its OWN line,
        # prefixed with a fixed sentinel so the PS parser can locate it in a mixed
        # log stream. The PS side parses this only to build the dedup key; the
        # control-flow decision (do-not-quarantine) rides on the exit CODE, not on
        # the parse. If parsing fails, PS falls back to the global
        # ``__github_credential__`` key and still fires the notification — a
        # malformed payload never suppresses a critical environment alert
        # (Einstein v3 condition 1, msg-1988).
        _emit_environment_terminal_payload(env_exc)
        logger.warning(
            "environment-terminal exit=2: pr=%s scope=%s status_code=%s",
            env_exc.pr.slug,
            env_exc.scope.value,
            env_exc.status_code,
        )
        sys.exit(2)
    except GitSyncDeferredError as deferred_exc:
        # ADR-2026-10-09-23 unit 1 (design v1.2 B-2): the GitHub API stayed transiently
        # unavailable through the retries while naming this thread's branch. Not this thread's
        # fault and not the clone's: no park, no quarantine; the wrapper reverts the launch and
        # notifies on the dirty-clone channel, and the next tick re-derives the name from n = 1.
        emit_git_sync_deferred_payload(deferred_exc)
        logger.warning(
            "git-sync deferred exit=%d: thread=%s candidate=%s detail=%s",
            GIT_SYNC_DEFERRED_EXIT_CODE,
            deferred_exc.thread_id,
            deferred_exc.candidate,
            deferred_exc.detail,
        )
        sys.exit(GIT_SYNC_DEFERRED_EXIT_CODE)
    except PreflightDeferredError as preflight_exc:
        # T-preflight-transient-gh-failure-quarantines-threads (design v3.2 D-4): P1 could not
        # confirm protection because GitHub stayed transiently unreachable (or the shared
        # deadline ran out) with no terminal problem established. The role was never started
        # (fail-closed). Not this thread's fault, so it must not reach exit 1 (retry ->
        # quarantine): a dedicated code the wrapper handles like exit 9 — launch reverted, no
        # quarantine, any existing retry-pending kept as is. The payload row only keys and
        # enriches the wrapper's notification.
        emit_preflight_deferred_payload(preflight_exc)
        logger.warning(
            "preflight deferred exit=%d: %s",
            PREFLIGHT_DEFERRED_EXIT_CODE,
            preflight_exc,
        )
        sys.exit(PREFLIGHT_DEFERRED_EXIT_CODE)
    except PreflightError as refused_exc:
        # T-preflight-failure-counts-toward-stall (design v3 D-1'', Bohr msg-9812): the preflight
        # REFUSED this run (P0/P1/P2/P3, or an unexpected exception it wrapped) before any role was
        # spawned. It used to propagate as SystemExit(message) = exit 1, which the wrapper counts as
        # a launch (launches_same_head -> STALLED "the role went silent") and as a thread failure
        # (retry -> quarantine). A dedicated code instead: the wrapper reverts the LAUNCH, leaves
        # retry-pending untouched, and notifies per candidate that the role was not started.
        # Fail-closed is unchanged. The payload row only feeds the notification.
        emit_preflight_refused_payload(refused_exc)
        logger.error(
            "preflight refused exit=%d check=%s: %s",
            PREFLIGHT_REFUSED_EXIT_CODE,
            refused_exc.check,
            refused_exc.detail,
        )
        sys.exit(PREFLIGHT_REFUSED_EXIT_CODE)
    except RefSnapshotUnrecordedError as snap_exc:
        # T-ref-snapshot-unreadable-file-blocks-thread-forever (design v2 D-2): the launch's ref
        # snapshot could not be read, recovered or written. A state-directory fault of this one
        # thread's file, not the clone's: a dedicated code so the wrapper skips only this candidate
        # (no repo parking, no quarantine, launch reverted) instead of parking the whole repo as
        # exit 8 does. The implementer was never started.
        emit_ref_snapshot_unrecorded_payload(snap_exc)
        logger.warning(
            "ref-snapshot-unrecorded exit=%d: %s",
            REF_SNAPSHOT_UNRECORDED_EXIT_CODE,
            snap_exc,
        )
        sys.exit(REF_SNAPSHOT_UNRECORDED_EXIT_CODE)
    except SlotContinuationRefused as slot_exc:
        # A4 (msg-9400 §3): slot mode refused a CONTINUE whose turn end did not record its work
        # as saved. This thread only is parked by the wrapper (exit 14), on the payload line
        # naming the quarantine path or the slot still leased; never the repo, never a retry.
        emit_slot_continue_refused_payload(slot_exc)
        logger.warning(
            "slot-continue-refused exit=%d: reason=%s path=%s %s",
            SLOT_CONTINUE_REFUSED_EXIT_CODE,
            slot_exc.verdict.reason,
            slot_exc.verdict.path,
            slot_exc.verdict.detail,
        )
        sys.exit(SLOT_CONTINUE_REFUSED_EXIT_CODE)
    except DirtyCloneError as dirty_exc:
        # T-timed-out-implementer-turn-leaves-dirty-shared-clone (design v4 D-2): the dispatch was
        # refused because ``[loop].repo_dir`` is not clean. Not this thread's fault, so it must not
        # reach the exit-1 path below (whose stop line the wrapper turns into retry → quarantine).
        # A dedicated exit code — not 2, which the wrapper reads as a GitHub credential fault even
        # when the payload row is unreadable (Einstein msg-5776 #2). The payload row only enriches
        # the notification; the wrapper's do-not-quarantine decision rides on the exit code.
        emit_dirty_clone_payload(dirty_exc)
        logger.warning(
            "dirty-clone exit=%d: repo_dir=%s reason=%s head=%s",
            DIRTY_CLONE_EXIT_CODE,
            dirty_exc.repo_dir,
            dirty_exc.reason.value,
            dirty_exc.head,
        )
        sys.exit(DIRTY_CLONE_EXIT_CODE)
    except TurnIsolationStop as stop:
        # ADR-2026-10-09-23 unit 2a wiring (msg-9439 W1-W3): the turn-isolation layer refused this
        # launch — the per-launch check did not pass (failure, timeout, any exception), the user is
        # a UPN, or the launcher route refused. A fact about the host, not this thread: exit 10 and
        # exactly one stop line, which carries a step and an object, never a value. The wrapper
        # stops the tick without quarantining anyone.
        print(stop.stop_line(), file=sys.stdout, flush=True)
        logger.warning("turn-isolation stop exit=%d", stop.exit_code)
        sys.exit(stop.exit_code)
    except BaseException as exc:
        # Exit-time SDK-error marker (T-sdk-is-error-loses-the-reason S-6,
        # second copy). Sequenced carefully because Python's default
        # ``sys.excepthook`` writes the traceback to stderr AFTER the except
        # block returns, and the wrapper's capture (``deploy/run-conductor-scheduled.ps1``:
        # ``$output = (& $inner *>&1) | …``) merges stderr into the same stream
        # it feeds into ``session_log_tail``. A plain ``raise`` here would let a
        # multi-frame async traceback (an ``SdkIsErrorSignal`` wrapped in
        # ``ClaudeCodeSdkDeliveryError`` inside ``asyncio.run`` easily spans
        # 30+ lines — the very shape observed in ``quarantine.json`` today)
        # push our marker out of the 50-line tail window, exactly the
        # regression the second copy exists to prevent. (PR #181 naysayer
        # review; the raise-site copy is the "belt", this is the "suspenders".)
        #
        # Fix: for the ``SdkIsErrorSignal`` case, PRINT the traceback ourselves
        # to stdout (same stream the marker uses, so their in-stream order is
        # deterministic — writes to two different pipes race for merge slots,
        # writes to the same pipe do not), THEN emit the marker, THEN exit
        # non-zero via ``sys.exit`` — whose ``SystemExit`` the default
        # excepthook special-cases NOT to print. So the marker is provably the
        # last thing on stdout, and the traceback is preserved above it.
        #
        # For any OTHER exception with no adapter-error snapshot (below) the
        # block is a no-op — the plain ``raise`` keeps existing behaviour.
        #
        # Adapter-error stop line (T-successful-turn-quarantined-on-sdk-lifecycle-failure, Bohr
        # msg-4440 D-2'): when the conductor recorded a snapshot in ``stop_slot`` (a dispatch
        # raised), this is the ONE place that prints ``conductor stopped: reason=adapter_error
        # … error_code=<code>`` — the conductor itself prints nothing for this case, so the
        # wrapper's ``Select-Object -Last 1`` parser can never read a second, emptier line.
        # Order: traceback → stop line → (SDK marker, if any) → ``sys.exit(1)``, which keeps the
        # PR #181 contract "the marker is the last stdout line". ``KeyboardInterrupt`` and
        # ``EnvironmentTerminalError`` are handled above and never reach here, so exit=2 and the
        # clean interrupt stay line-free. No snapshot (a failure outside the dispatch) keeps the
        # pre-change behaviour exactly.
        # T-transient-naysayer-502-should-not-quarantine D-2 (v2.1): exit 16 ONLY when the exception
        # ending the run is the very ``NaysayerBackendHeld`` object the conductor recorded — no
        # ``__cause__`` / ``__context__`` walk, so a wrapper of it or a failure raised while
        # handling it stays on the exit-1 path below. Pinned by
        # ``tests/test_naysayer_backend_held_exit.py``. The wrapper waits for the hold (D-3/D-4).
        held = stop_slot.naysayer_held
        if isinstance(exc, NaysayerBackendHeld) and held is exc:
            import traceback

            traceback.print_exception(exc, file=sys.stdout)
            print(lexora_failure_line(exc.failure), file=sys.stdout)
            print(naysayer_held_payload_line(exc), file=sys.stdout)
            sys.stdout.flush()
            logger.warning(
                "naysayer backend held exit=%d role=%s lexora_reason=%s",
                NAYSAYER_BACKEND_HELD_EXIT_CODE,
                exc.role,
                exc.failure.reason,
            )
            sys.exit(NAYSAYER_BACKEND_HELD_EXIT_CODE)
        # D-5: a run that ends on any other failure still names a recognised Lexora reason
        # (``codex_failed`` included) in one fixed line, so the quarantine record is not
        # ``unknown``. Display only: this walk decides no exit code.
        lexora_failure = lexora_failure_for_display(exc)
        sig = find_sdk_error_signal(exc)
        snapshot = stop_slot.snapshot
        # T-naysayer-attestation-preflight-counts-toward-stall (Bohr msg-10333 v2.1 D-2''): the
        # first spawn of the run was refused before anything started (the naysayer's pre-start
        # checks, or the dispatcher's two refusals) and no role was spawned before it. All of: the
        # conductor's record, the marker on the exception chain, no snapshot, no SDK signal — any
        # one missing keeps the exit-1 path below ("unknown → counted"). The sweep treats exit 15
        # as a launch deferral (LAUNCH reverted, no quarantine, retried with a growing delay);
        # the stall-ledger notifies once per cause after an hour (Takahito 2026-12-02).
        spawn_refused = stop_slot.spawn_refused
        if (
            spawn_refused is not None
            and snapshot is None
            and sig is None
            and chain_has_spawn_refusal(exc)
        ):
            import traceback

            traceback.print_exception(exc, file=sys.stdout)
            sys.stdout.flush()
            emit_spawn_refused_payload(spawn_refused)
            logger.error(
                "spawn refused before start exit=%d role=%s exc_type=%s: %s",
                SPAWN_REFUSED_BEFORE_START_EXIT_CODE,
                spawn_refused.role,
                spawn_refused.exc_type,
                spawn_refused.detail,
            )
            sys.exit(SPAWN_REFUSED_BEFORE_START_EXIT_CODE)
        if sig is None and snapshot is None and lexora_failure is None:
            raise
        import traceback

        traceback.print_exception(exc, file=sys.stdout)
        sys.stdout.flush()
        if lexora_failure is not None:
            print(lexora_failure_line(lexora_failure), file=sys.stdout)
            sys.stdout.flush()
        if snapshot is not None:
            print(format_adapter_error_stop_line(snapshot), file=sys.stdout)
            sys.stdout.flush()
        if sig is not None:
            emit_sdk_error_marker(sig.detail)
            sys.stdout.flush()
        # SystemExit with an int argument bypasses the default excepthook's
        # traceback print, so nothing more lands on stderr after the marker.
        # Exit code stays 1 to match the pre-change behaviour the wrapper's
        # ``if ($code -ne 0)`` branch relies on.
        sys.exit(1)


__all__ = [
    "PreflightError",
    "Stage3Conductor",
    "Stage3Loop",
    "Stage3ProposerAdapter",
    "build_conductor",
    "build_implementer",
    "build_loop",
    "build_naysayer",
    "build_pr_review_driver",
    "build_proposer",
    "build_registry",
    "build_watches",
    "format_adapter_error_stop_line",
    "main",
    "run_conductor",
    "run_loop",
]


# `python -m spirrow_mindwire.loop_runner` is how deploy/run-conductor.ps1 launches the daemon
# (T-composer-entrypoint-missing-drops-decision-cards D-1'). Going through the venv's python.exe
# instead of `.venv\Scripts\mindwire-loop.exe` means a running conductor no longer holds the
# package's console-script exe open, so `uv sync --reinstall-package spirrow-mindwire` cannot stop
# part-way on `os error 32` against it and leave other entry points missing.
if __name__ == "__main__":  # pragma: no cover
    main()
