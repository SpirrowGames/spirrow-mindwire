"""Configuration loading for Spirrow MindWire.

Settings are loaded from (in increasing priority):
1. Production-ready defaults baked into the models below
2. Optional TOML file at ``<data_dir>/config/mindwire.toml`` (silently
   skipped if absent — zero-config startup is supported)
3. Environment variables prefixed ``MINDWIRE_`` with ``__`` as the nested
   delimiter (e.g. ``MINDWIRE_WATCHER__MAX_CONCURRENT_THREADS=8``)

All models forbid unknown keys (``extra='forbid'``) so typos surface
immediately. The ``schema_version`` field is pinned to
``SCHEMA_VERSION``; loading a TOML with a different version is a hard
error.
"""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from pathlib import Path
from typing import Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StrictBool,
    ValidationError,
    field_validator,
    model_validator,
)
from pydantic_settings import (
    BaseSettings,
    PydanticBaseSettingsSource,
    SettingsConfigDict,
    TomlConfigSettingsSource,
)

from .value_objects import Role

CONFIG_SCHEMA_VERSION = 1
"""Version of the ``mindwire.toml`` configuration schema.

Distinct from data-model schema versions (`spirrow_mindwire.schema`) so
config and on-disk data formats can evolve on independent cadences.
"""

DEFAULT_DATA_DIR = Path.home() / "spirrow-mindwire-data"

# Single source of truth for the conductor's runaway round-cap default, shared by
# ``ConductorConfig.max_rounds`` (here) and the ``Conductor`` ctor default
# (``conductor.core`` imports this) so the two cannot drift (PR-2b-3 D-2).
DEFAULT_CONDUCTOR_MAX_ROUNDS = 40
# Wall-clock budgets for one conductor run (msg-5496 / msg-5498 W-5). Measured on the loop host's
# sweep logs, 2026-08-02 .. 2026-10-02: 5,533 runs, p99 = 2,625 s. Soft = p99 x 1.5 (rounded),
# hard = soft + 15 min. Both stay under Task Scheduler's ExecutionTimeLimit (PT4H).
DEFAULT_CONDUCTOR_RUN_BUDGET_S = 3940.0
DEFAULT_CONDUCTOR_RUN_HARD_BUDGET_S = 4840.0


class _StrictModel(BaseModel):
    """Base for *config* sub-models: forbid extras only.

    Deliberately distinct from :class:`spirrow_mindwire.schema.StrictModel`
    (which is also ``frozen=True`` + ``populate_by_name=True``).
    Settings models are intentionally kept mutable in Phase 0 because
    pydantic-settings' env-override path interacts with frozen models
    in ways we haven't audited; once that's verified we can promote to
    ``frozen=True``.

    Kept as two separate bases (instead of one shared one) because
    config and schema live in their own layers — see
    ``feedback_decoupling_preference`` — and the leading underscore
    keeps this base out of the public API of this module.
    """

    model_config = ConfigDict(extra="forbid")


class PathsConfig(_StrictModel):
    """Filesystem layout under ``data_dir``.

    All sub-paths are derived from ``data_dir`` so installations only
    need to set one root.
    """

    data_dir: Path = DEFAULT_DATA_DIR

    @property
    def config_dir(self) -> Path:
        return self.data_dir / "config"

    @property
    def new_dir(self) -> Path:
        return self.data_dir / "new"

    @property
    def threads_dir(self) -> Path:
        return self.data_dir / "threads"

    @property
    def archive_dir(self) -> Path:
        return self.data_dir / "archive"

    @property
    def logs_dir(self) -> Path:
        return self.data_dir / "logs"


class LoggingConfig(_StrictModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    format: Literal["json", "console"] = "json"


class WatcherConfig(_StrictModel):
    """Watcher runtime tuning. Defaults are the T06+Feature2-confirmed values.

    Feature 2 sub-PR 3 (retry) consumes :attr:`retry_backoff_seconds` /
    :attr:`retry_jitter` / :attr:`max_retries` together in the
    dispatcher's per-thread retry loop. See
    docs/feature-2-design.md §4 (config audit) and §5.1 sub-PR 3
    (retry semantics) for the design rationale, dogfooding hedge, and
    re-audit triggers (FI-3 / FI-4).
    """

    dedup_ttl_seconds: float = Field(default=5.0, gt=0)
    max_concurrent_threads: int = Field(default=4, ge=1)
    polling_mode: bool = False
    idle_timeout_seconds: float = Field(default=300.0, gt=0)
    absolute_timeout_seconds: float = Field(default=3600.0, gt=0)
    retry_backoff_seconds: tuple[float, ...] = (5.0, 30.0, 120.0)
    """Sleep durations between successive retry attempts in seconds.

    Indexed by *retry attempt number minus 1* — element ``[i]`` is the
    sleep before retry attempt ``i+1``. For the default
    ``(5.0, 30.0, 120.0)`` paired with ``max_retries=3``:

    - attempt 0 (initial invoke) fails → sleep 5s  → attempt 1
    - attempt 1 fails              → sleep 30s → attempt 2
    - attempt 2 fails              → sleep 120s → attempt 3
    - attempt 3 fails              → terminated (retry-exhausted)

    So the **maximum per-_run_thread retry duration ≈ sum(retry_backoff_seconds)**
    (= 155s for the default tuple, excluding the invoke latency itself).
    Subsequent live events for the same (thread_id, seq) within this
    window are gated by :attr:`dedup_ttl_seconds` (=5s default — much
    shorter than the retry duration, so duplicate events that arrive
    *while a retry sleep is in progress* are not deduped by
    the dedup cache alone; the per-thread asyncio lock in the Phase 0/1
    dispatcher (removed in T-unified-stop-watchdog PR-3) serialized them,
    so they waited until the retry session ended).

    Validation (sub-PR 3 O-2 (b) audit): the tuple must be non-strictly
    monotonic (each element ≥ the previous one) to keep backoff
    "exponential-ish" interpretable, and its length must be ≥
    :attr:`max_retries` so the retry loop never indexes past the end.
    Both checks are enforced via Pydantic validators (see below).
    """

    retry_jitter: float = Field(default=0.2, ge=0, le=1)
    """Fractional jitter applied to each backoff sleep.

    Actual sleep = ``backoff_seconds * (1 + uniform(-retry_jitter, +retry_jitter))``.
    A value of ``0`` disables jitter; ``1`` doubles or zeros the sleep.
    See docs/feature-2-design.md §4.1 (dogfooding-pending re-audit).
    """

    max_retries: int = Field(default=3, ge=0)
    """Maximum retry attempts after the initial invoke (per _run_thread).

    ``max_retries=N`` means the loop tries ``N+1`` total times (1 initial
    + N retries). ``max_retries=0`` disables retry: a single transient
    failure terminates the thread with ``retry-exhausted``.

    Note: this is the **per-_run_thread gate**, not the cumulative cap on
    ``ThreadMeta.retry_count`` (which is an audit-trail counter that can
    grow across multiple _run_thread invocations via startup_full_scan
    requeue). See docs/feature-2-design.md §3.5 (retry_count semantics)
    and FI-3 dogfooding re-audit.
    """

    orphan_tmp_cleanup_age_seconds: float = Field(default=300.0, gt=0)

    @field_validator("retry_backoff_seconds")
    @classmethod
    def _retry_backoff_monotonic(cls, v: tuple[float, ...]) -> tuple[float, ...]:
        """Enforce non-strict monotonic increase of retry_backoff_seconds.

        Equal-adjacent values are allowed (= flat segments such as
        ``(5.0, 5.0, 30.0)``); strict decrease is rejected. Empty
        tuples are allowed at this layer — the cross-field
        ``len(retry_backoff_seconds) >= max_retries`` check lives on
        the model validator below so the error message can name both
        fields.
        """
        for i in range(1, len(v)):
            if v[i] < v[i - 1]:
                raise ValueError(
                    "retry_backoff_seconds must be non-strictly monotonic "
                    "(each element ≥ the previous one); "
                    f"got {v} (index {i}: {v[i]} < index {i - 1}: {v[i - 1]})"
                )
            if v[i] < 0:
                raise ValueError(f"retry_backoff_seconds must contain non-negative values; got {v}")
        if v and v[0] < 0:
            raise ValueError(f"retry_backoff_seconds must contain non-negative values; got {v}")
        return v

    @model_validator(mode="after")
    def _retry_backoff_length_covers_max_retries(self) -> Self:
        """Cross-field: ``len(retry_backoff_seconds) >= max_retries``.

        The dispatcher's retry loop indexes ``retry_backoff_seconds[attempt]``
        for ``attempt in range(max_retries)`` (see dispatcher module
        docstring). A shorter tuple would raise ``IndexError`` mid-retry,
        which is a configuration bug we want to surface at load time.
        """
        if len(self.retry_backoff_seconds) < self.max_retries:
            raise ValueError(
                f"retry_backoff_seconds length ({len(self.retry_backoff_seconds)}) "
                f"must be >= max_retries ({self.max_retries}) — the retry loop "
                f"indexes retry_backoff_seconds[attempt] for "
                f"attempt in [0, max_retries-1]; configure either a longer "
                f"retry_backoff_seconds tuple or a smaller max_retries"
            )
        return self


class ExtraMCPServerConfig(_StrictModel):
    """One entry under ``[claude_code.extra_mcp_servers.<name>]``.

    Phase 0 supports stdio MCP servers only; HTTP/SSE transports may be
    added later when a real use case appears.
    """

    type: Literal["stdio"] = "stdio"
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = Field(default_factory=dict)
    allowed_tools: tuple[str, ...] = ()


class ClaudeCodeConfig(_StrictModel):
    allowed_tool_profile: Literal["minimal", "readonly"] = "readonly"
    extra_mcp_servers: dict[str, ExtraMCPServerConfig] = Field(default_factory=dict)


class PhanthandConfig(_StrictModel):
    endpoint: str = "http://localhost:7300"
    api_key_env: str = "PHANTHAND_API_KEY"
    timeout_seconds: float = Field(default=10.0, gt=0)


class MCPServerConfig(_StrictModel):
    """HTTP MCP write server (``mindwire-mcp-server``) runtime settings.

    The write server is a Phase 1 Feature 3-A addition (sub-PR 2). It is
    a *separate* process from the in-process MCP server used by
    claude-code during watcher dispatch — the `[claude_code]` /
    ``extra_mcp_servers`` tree is unrelated. ``mindwire-mcp`` (the
    read-only stub at :mod:`spirrow_mindwire.mcp_server`) is also
    unrelated and unaffected by this config block; see
    docs/feature-3-design.md §2.1 for the 3-layer separation rationale.

    Defaults are production-ready (see [[feedback_config_defaults_first]]):

    - ``host = "127.0.0.1"`` matches the Phanthand precedent — the write
      server exposes file-system-mutating tools, so binding to localhost
      is the safe-by-default surface. Operators who run the write server
      on a separate host must override this explicitly.
    - ``port = 7400`` sits one decade above phanthand's ``7300`` so the
      two Spirrow services form an adjacent range without colliding.
    - ``api_key_env`` names the environment variable holding the bearer
      token (= the *name*, not the value — secrets stay out of TOML and
      the value is read at process start).
    """

    host: str = "127.0.0.1"
    port: int = Field(default=7400, ge=1, le=65535)
    api_key_env: str = "MINDWIRE_MCP_API_KEY"


class LoopWatchConfig(_StrictModel):
    """One ``(thread, role)`` the Stage 3 loop daemon watches (ADR-2026-05-21-06 §7).

    Mirrors :class:`spirrow_mindwire.magickit.watcher.WatchSpec` in config form:
    the daemon turns each entry into a ``WatchSpec`` at startup. ``instance_id``
    is optional (defaults to ``mint_instance_id(role)`` = ``"{role}-1"`` in the
    watcher); ``baseline`` follows the watcher default (mark current messages
    seen without dispatching, so the daemon acts only on messages arriving after
    start).

    Topology invariant (T-stage3-loop-wiring msg-385 §5(a)): each *thread* must
    carry exactly **one** auto-replying role — the watcher dedups per
    ``(thread, msg_id)`` and the SDK adapters reply to every message, so two
    auto-reply roles on one thread would steal each other's messages / ping-pong.
    The operator is responsible for not listing two auto-reply roles for the same
    ``thread_id`` (the naysayer's PR-review thread is wired separately via
    :class:`spirrow_mindwire.orchestrator.PrReviewOrchestrator`).
    """

    thread_id: str
    role: Role
    instance_id: str = ""
    baseline: bool = True


class Stage3LoopConfig(_StrictModel):
    """Stage 3 autonomous-loop daemon (``mindwire-loop``) settings.

    Distinct from the Phase 0 relay watcher (:class:`WatcherConfig`) — this
    configures the ``ChatroomWatcher``-backed RoleAdapter loop (proposer /
    implementer / naysayer over the magickit chatroom), not the file-relay
    ``ThreadDispatcher``.

    Secrets and inference endpoints stay **out** of this config (and out of
    TOML): the implementer's inference base URL
    (``MINDWIRE_IMPLEMENTER_BASE_URL``), the design-time naysayer's base URL
    (``MINDWIRE_NAYSAYER_BASE_URL`` → Lexora's ``naysayer`` / Gemini tier; the
    naysayer adapter refuses to spawn without it, so leaving it unset silently
    disables the loop's independent-review leg), the Lexora URL
    (``MINDWIRE_LEXORA_URL``) and the naysayer's GitHub token
    (``MINDWIRE_NAYSAYER_GITHUB_TOKEN``) are resolved from the environment by the
    adapters themselves at spawn (the same "env name, not value, in config"
    principle as :class:`PhanthandConfig`). The magickit chatroom MCP URL
    (``MINDWIRE_MAGICKIT_MCP_URL``) likewise comes from the env / its in-code
    default. See ``docs/deploy.md`` for the unattended-daemon runbook (ADR-18).
    """

    project: str = "spirrow-mindwire"
    poll_interval_seconds: float = Field(default=5.0, gt=0)
    repo_dir: Path | None = None
    """Working directory the proposer + implementer SDK sessions operate in.

    Required to run the loop (the implementer edits / builds / commits here).
    ``None`` is a config error surfaced at daemon startup, not load time, so a
    process that only reads other settings is unaffected.
    """

    role_model: str | None = None
    """Model the proposer + implementer sessions run on; ``None`` = the CLI's default.

    An alias (``opus`` / ``sonnet`` / ``haiku``) or a full model id
    (``claude-opus-5-5``). It reaches exactly the two roles that route inference
    to Anthropic. The design-time naysayer is **not** covered and must not be:
    its model is the Lexora ``naysayer`` tier, which is what makes the review
    leg a different distribution from the proposer it reviews (ADR-05 §5), so it
    is decided in ``naysayer.principles``, not here.

    A model newer than the bundled CLI is rejected by the API rather than by the
    SDK, so this usually has to be set together with :attr:`role_cli_path` —
    ``adapters/_cli_selection`` has the measured versions and the failure text.
    """

    role_cli_path: Path | None = None
    """Claude Code executable the proposer + implementer sessions run on.

    ``None`` (the default) uses the CLI vendored inside ``claude-agent-sdk``,
    which is what every session used before this setting existed. Set it to
    reach a model the vendored CLI is too old for — but note that it points at a
    binary this repo does not pin, and Claude Code updates itself in place, so
    the version a role session runs can change with no deploy and no diff.

    Deliberately does not reach the naysayer: a newer CLI breaks its
    Lexora-gateway route outright (HTTP 422). See ``adapters/_cli_selection``.
    """

    slots_root: Path | None = None
    """Root of the per-thread clone slots (T-ephemeral-impl-clone-slot-per-thread, msg-8061).

    ``None`` (the default) keeps the single shared ``repo_dir`` clone with exactly today's
    behaviour (INV-0). When set, each turn borrows one slot of a finite per-repo pool
    ``<slots_root>/<repo>/slot-NN/`` (``NN`` = ``01`` .. :attr:`slots_per_repo`), provisioned from
    the bare mirror ``<slots_root>/<repo>.git`` and returned when the turn ends (human ruling
    msg-9385 option A, design msg-9386 D-1 改訂; :mod:`spirrow_mindwire.clone_slot`). Each slot
    path is marked trusted by a person at deploy time; MindWire never writes Claude Code's config.

    Accepted since A4 (msg-9875 item 2). The sweep wrapper borrows the slot before the launch
    (``mindwire slot-prep``), points ``repo_dir`` at it, and hands it back at turn end
    (``mindwire slot-finish``); the conductor then decides a later CONTINUE from the turn end's
    ``slot_turn_result`` row instead of judging the clone
    (:mod:`spirrow_mindwire.slot_continuation`).
    Enabling it is a separate deploy step (steps in the A4 PR body), never a default.
    """

    slots_per_repo: int | None = Field(default=None, ge=1)
    """How many slots each repo's pool has (msg-9386 D-1 改訂 1). ``None`` = the default.

    The default is the executor pool's parallelism when an executor pool is configured, else 1
    (1 is today's one-clone-per-repo parallelism). No executor-pool setting exists in this config
    yet, so the default currently resolves to 1 (:meth:`resolved_slots_per_repo`).
    """

    def resolved_slots_per_repo(self) -> int:
        """:attr:`slots_per_repo` when set; else 1 (no executor-pool parallelism is configured)."""
        return self.slots_per_repo if self.slots_per_repo is not None else 1

    watches: tuple[LoopWatchConfig, ...] = ()

    @field_validator("role_model", "role_cli_path", "repo_dir", "slots_root", mode="before")
    @classmethod
    def _blank_means_unset(cls, v: object) -> object:
        """Treat an empty / whitespace-only value as "not configured".

        These are routinely cleared by blanking the env var
        (``MINDWIRE_LOOP__ROLE_MODEL=``) rather than unsetting it. Without this,
        ``role_model`` would send ``--model ""`` and ``role_cli_path`` would
        coerce to ``Path(".")`` — a directory offered to the SDK as an
        executable — which are two confusing failures for one obvious intent.

        ``repo_dir`` joined for the same ``Path(".")`` trap (T42 PR, PR #357 gate advisory):
        ``repo_dir = ""`` would become the current directory, pass T44's ``is_dir()`` check
        and point the implementer at wherever the daemon happened to start. Read as unset, it
        takes T44's ``repo_dir_unset`` stand-down instead.
        """
        if isinstance(v, str) and not v.strip():
            return None
        return v


class ConductorConfig(_StrictModel):
    """NEXT-driven design-loop conductor (``mindwire-loop --mode conductor``) settings.

    The conductor (``T-cross-thread-relay-conductor`` Tier-C decide msg-523) drives **one** design
    task thread serially: it reads the latest message's ``NEXT: <participant>`` handoff and
    dispatches exactly that one participant, replacing the design-loop ``ChatroomWatcher``
    auto-reply intake (Obj1). The adapters, inference endpoints, ``project`` and ``repo_dir`` are
    shared with :class:`Stage3LoopConfig` (``[loop]``) — this block only adds the conductor knobs:

    - ``task_thread_id`` — the single design thread the conductor drives (1 task = 1 thread).
    - ``roster`` — the chatroom identity→role map (e.g. ``{"Bohr": "proposer", ...}``). The
      ``NEXT:`` vocabulary is the persona name, and the conductor authors each reply under that
      name; the reserved ``human`` / ``none`` sentinels are not roster entries.
    - ``naysayer_identity`` — the roster persona that fills the independent naysayer slot; Obj2's
      forced-consultation recognises a naysayer turn by this mapping, so it **must** map to the
      naysayer role in ``roster`` (the :class:`~spirrow_mindwire.conductor.core.Conductor` ctor
      enforces this fail-loud — Tier B msg-529).

    All three required fields default empty and are validated at **daemon startup** (not load time,
    mirroring :attr:`Stage3LoopConfig.repo_dir`) so a process that only reads other settings is
    unaffected.
    """

    task_thread_id: str = ""
    roster: dict[str, Role] = Field(default_factory=dict)
    naysayer_identity: str = ""
    human_identity: str = "human"
    """The chatroom persona whose authored Tier-C decide may direct the implementer — carve-out ①
    of the conductor's design→implement gate (PR-2b-3 D-1 / flag-1).

    Defaults to the reserved ``human`` token (the ``Conductor`` ctor default). Set it to the name
    the human posts Tier-C GOs under; a GO authored under a relay name (not this identity) never
    fires the carve-out — the flag-1 gap. An empty value disables the carve-out entirely (fail-safe:
    every design→implement handoff hard-rejects).

    Author trust is the **environment** trust model (D-3): the loop-level gate is best-effort
    noise-reduction; the authoritative guard that changes never reach ``main`` is the human's manual
    merge (the same stance as the implementer allow-list)."""
    tier_c_recorders: list[str] = Field(default_factory=list)
    """Authors whose ``TIER-C-RESOLVED: <msg-id> decided-by=<human_identity> on=YYYY-MM-DD`` lines
    discharge the named Tier-C declaration from guard (i)'s G1 latch
    (T-guard-i-latches-on-discharged-tierc-line msg-7202 §2 (a) / msg-7204).

    This is the record of a human decision given OUTSIDE the chatroom (e.g. ``["Fermi"]``;
    ``operator`` was retired on 2026-11-10, T-retire-operator-identity-and-scope-next-fermi).
    Empty (the default) = only a human post unlatches G1, the previous behaviour. A recorder
    holding proposer / implementer / naysayer in a thread's ``roster`` is ignored in that thread
    (an agent must not unlatch its own proceed); the daemon still starts and logs a WARNING for
    the overlap. Same author-string trust as ``human_identity``."""
    max_rounds: int = Field(default=DEFAULT_CONDUCTOR_MAX_ROUNDS, ge=1)
    """Runaway backstop: the maximum number of serial turns before the conductor stops.

    Defaults to :data:`DEFAULT_CONDUCTOR_MAX_ROUNDS` — the single SOT shared with the
    :class:`~spirrow_mindwire.conductor.core.Conductor` ctor default (PR-2b-3 D-2); a turn that does
    not converge to ``NEXT: human`` / ``none`` within this many rounds stops at the round cap.
    """
    run_budget_s: float = Field(default=DEFAULT_CONDUCTOR_RUN_BUDGET_S, gt=0)
    """Soft wall-clock budget for one conductor run, in seconds (msg-5496 / msg-5498 W-1).

    When it expires the conductor writes ``conductor.run_timeout``, cancels the run, posts a stop
    notice ending ``NEXT: human`` and exits (0 if posted, 5 if not). See
    :mod:`spirrow_mindwire.conductor.run_budget`."""
    run_hard_budget_s: float = Field(default=DEFAULT_CONDUCTOR_RUN_HARD_BUDGET_S, gt=0)
    """Hard wall-clock budget, in seconds, enforced OUTSIDE the process by
    ``deploy/run-conductor.ps1`` (kill the process tree, exit 6; exit 7 if the kill is not
    confirmed). Python only checks, at daemon startup, that it exceeds ``run_budget_s`` plus the
    stop-notice post budget; the PowerShell side reads the same key (env
    ``MINDWIRE_CONDUCTOR__RUN_HARD_BUDGET_S`` first, then this TOML key, then its copy of the
    default, which a test pins to :data:`DEFAULT_CONDUCTOR_RUN_HARD_BUDGET_S`)."""
    identity_embodiment: dict[str, str] = Field(default_factory=dict)
    """Identities the conductor must NOT spawn, by稼働形態 (ADR-2026-09-14-21 D-2 / D-3).

    ``{"Fermi": "web_ai_chat"}`` shape; the values are Prismind's ``embodiment`` enum
    (``web_ai_chat`` / ``terminal_coding_agent`` / ``duet_app`` / ``unknown``). Anything other than
    ``terminal_coding_agent`` means "no adapter here can start this" and a ``NEXT:`` naming it
    stops at the human instead of spawning.

    The ADR's own entries (Fermi, and Noether = ``duet_app`` from
    T-noether-duet-background-identity) ship as defaults in
    :data:`~spirrow_mindwire.identity.embodiment.DEFAULT_IDENTITY_EMBODIMENT` and do NOT need
    to be repeated here — a loop host that never wrote this block still refuses to spawn them.
    Entries here are merged OVER the defaults on the normalised key, so this is also how a
    shipped default would be corrected without a release — but never to
    ``terminal_coding_agent``: a shipped default mapped to the spawnable value is refused at
    load with :class:`ValueError` (ADR-2026-09-14-21 D-2; pinned by
    ``tests/test_unspawnable_target_stop.py::test_a_shipped_default_cannot_be_made_spawnable``).
    An identity named in neither is
    spawnable: the roster is already the operator's statement that a persona is driven from
    here."""

    identity_claim_enabled: bool = False
    """T48 identity exclusive claim (design v6, thread T48-identity-exclusive-claim msg-13874):
    **reserved and ineffective in both states** (gate #759 round 2 obj 1). The production
    builder ``loop_runner.build_identity_claim_gate`` builds no gate whatever this says, so no
    claim tool is called and spawning is not protected by an identity claim; when True it only
    logs a warning that identity claims stay off. It takes effect once the claim lifecycle
    (recovery, heartbeat, notices, executor attribution) is wired. Pinned by
    ``tests/test_identity_claim_gate.py::test_config_switch_defaults_off`` and
    ``tests/test_identity_claim_gate.py::test_loop_builds_no_gate_regardless_of_switch``."""

    force_naysayer_only_on_explicit_human: bool = False
    """Cost lever: when True, the conductor forces an Obj2 naysayer consult ONLY on an explicit
    ``NEXT: human`` (the genuine Tier-C handoff) — not on a guard-(i) design→implement redirect
    or an ABSENT / Q-A un-routed turn, which then fall straight through to the human. Default False
    preserves the baseline (force on every human-terminal). Set via
    ``MINDWIRE_CONDUCTOR__FORCE_NAYSAYER_ONLY_ON_EXPLICIT_HUMAN=true``. The per-segment
    single-consult bound (``_naysayer_consulted``) is unchanged either way; this only narrows WHICH
    terminals trigger the forced consult, trimming redundant design-loop naysayer (Gemini) calls
    while keeping the independent review at real Tier-C handoffs."""

    continue_cap: dict[str, int] = Field(default_factory=dict)
    """Per-project cap on implementer self-continuations per chain
    (T-implementer-self-continuation PR-2, Bohr msg-7971 §1 / msg-7973 Obj-1-1).

    ``{"spirrow-verimend" = 2}`` shape: project → cap. A project with no key gets
    :data:`~spirrow_mindwire.conductor.continuation.DEFAULT_CONTINUE_CAP` (3); see
    :meth:`continue_cap_for`. Each value must be a positive integer, and nothing else: ``0``, a
    negative number, a float (``1.5``, and ``2.0`` too), a boolean and a string (``"3"``) all
    refuse the config at load time. Nothing is rounded or coerced and nothing falls back to the
    default: the cap counts turns, and a value bent into some other number would leave nobody
    sure which cap is in force."""

    @field_validator("continue_cap", mode="before")
    @classmethod
    def _continue_cap_positive_ints(cls, value: object) -> object:
        # mode="before" so pydantic's lax int coercion ("3" -> 3, True -> 1, 2.0 -> 2) never runs.
        if not isinstance(value, dict):
            return value  # the dict[str, int] annotation rejects it
        for project, cap in value.items():
            # ``bool`` is an ``int`` subclass: rule it out first (msg-7973 Obj-1-1).
            if isinstance(cap, bool) or not isinstance(cap, int):
                raise ValueError(
                    f"conductor.continue_cap[{project!r}] must be a positive integer, "
                    f"got {type(cap).__name__} {cap!r}"
                )
            if cap < 1:
                raise ValueError(
                    f"conductor.continue_cap[{project!r}] must be a positive integer, got {cap!r}"
                )
        return value

    def continue_cap_for(self, project: str) -> int | None:
        """The configured cap for ``project``, or ``None`` when the project has no key."""
        return self.continue_cap.get(project)


class DeciderThresholdsConfig(_StrictModel):
    """``[decider.thresholds]`` — Decider 合成規則の閾値 (v3.4 §3.4)。

    Track B (``handoff_valid`` / ``made_progress``) と Tier-C の合成に
    使う 3 系列の閾値。既定値は v3.4 の暫定値でそのまま採り、shadow
    データを 1〜2 週貯めてから較正する (§10 open question)。

    Tier-C の閾値は :class:`~spirrow_mindwire.decider.verdict.TierCThresholds`
    に渡されるため、意味論の SOT は同 dataclass の docstring を参照する
    こと。 config は「値の入り口」だけを担う。
    """

    # Track B (step 1 では adapter / hook 未着地 ∴ 参照点 0、拡張性
    # 担保のため config には保持する)。 §4.7。
    handoff_valid_min: float = Field(default=0.30, ge=0.0, le=1.0)
    made_progress_min: float = Field(default=0.25, ge=0.0, le=1.0)
    min_confidence: float = Field(default=0.60, ge=0.0, le=1.0)

    # Tier-C 3 値 (§3.4 [decider.thresholds] + verdict.py のヘルパと対応)。
    # genuine 系: 3 問の和 (§4.4) ∴ 論理上限 3.0。
    # spurious 系: 3 問の max (§4.4) ∴ 論理上限 1.0 — le=3.0 で受理すると
    # spurious_min > 1.0 が silently 通り LIKELY_NOT が到達不能になる
    # (PR #337 pr-gate BLOCKING correctness)。TierCThresholds の
    # __post_init__ と bound を揃える。
    tierc_genuine_min: float = Field(default=0.60, ge=0.0, le=3.0)
    tierc_genuine_max: float = Field(default=0.40, ge=0.0, le=3.0)
    tierc_spurious_min: float = Field(default=0.60, ge=0.0, le=1.0)

    # Tier-C v2 (T-decider-tierc-v2-all-escalations msg-4380 Δ4): ``should_ask_human`` 1 本。
    # >= ask_min → CONFIRMED / < not_ask_max → LIKELY_NOT / それ以外 UNSURE。 初期値は v1 の
    # 0.60 / 0.40 を流用し replay 前に固定 (事前登録)。意味論の SOT は
    # :class:`~spirrow_mindwire.decider.verdict.TierCV2Thresholds`。
    tierc_v2_ask_min: float = Field(default=0.60, ge=0.0, le=1.0)
    tierc_v2_not_ask_max: float = Field(default=0.40, ge=0.0, le=1.0)

    @model_validator(mode="after")
    def _v2_bands_do_not_overlap(self) -> Self:
        if self.tierc_v2_not_ask_max > self.tierc_v2_ask_min:
            raise ValueError(
                f"tierc_v2_not_ask_max={self.tierc_v2_not_ask_max} must be <= "
                f"tierc_v2_ask_min={self.tierc_v2_ask_min}"
            )
        return self


class DeciderTierCSourceConfig(_StrictModel):
    """``[decider.tierc.source]`` — where the live Decider reads the six articles from
    (T-tierc-rules-source-in-spirrow-docs, Fermi msg-11806 D-4, Bohr msg-11809 §3).

    The canonical text is spirrow-docs ``main`` (D-1). It is read through Magickit first and,
    when Magickit does not answer with a valid version, from a dedicated ``--no-checkout`` clone
    of spirrow-docs at :attr:`docs_clone` (default ``<data_dir>/spirrow-docs-ro`` —
    :func:`resolve_tierc_docs_clone`). The ref read is ``origin/main`` and is not configurable.
    """

    docs_clone: Path | None = None
    docs_path: str = "docs/platform/tierc_rules.toml"
    fetch_min_interval_s: float = Field(default=300.0, ge=0.0)


class DeciderTierCConfig(_StrictModel):
    """``[decider.tierc]`` — Tier-C フック (§3.3.b) の運用モード。

    4 値 (Fermi msg-4066/4067 DECIDED #1、msg-4063 で追加):

    * ``off`` — フックそのものが走らない。 step 1 では default だった。
    * ``shadow`` — grey-zone gating → ``evaluate_tierc`` → ``log_decision``
      まで走らせ、annotation / bounce は一切しない。 意味論は
      :attr:`NaysayerGatingConfig.shadow` (D12 の一般フック shadow) と
      parity — 実動作を変えない (``stop`` 不変、人への通知不変) ∴ D2
      単調性を破らない。 Tier-C を lexora `/v1/decide` main 着地待ちで
      先行走行させるための log-only モード。 **step 2 以降の default**
      (Bohr msg-4180 §4)。 ``[decider].backend`` の default は ``off`` の
      ままなので、 default 設定では Decider は構築されず HTTP も飛ばない
      (``adapters.decider_lexora.build_decider`` が ``None`` を返す)。
      有効化は ``MINDWIRE_DECIDER_BACKEND=lexora`` + ``MINDWIRE_LEXORA_URL``。
    * ``annotate`` — DECIDED 2e-2 (msg-5141): 人に届いた ``NEXT: human`` に、digest で
      ``Jev: should_ask_human=p (未検証、AUC 未確立) — <該当ルール>`` を 1 行付け、p の低い
      ものを下に並べる。 届く・止まる・routing は変えない (D20)。 書き先は
      ``<data_dir>/state/tierc_annotations.jsonl`` (:mod:`.decider.annotation`)。
      ``bounce`` も同じ注釈を書く (差し戻さずに人へ届いたものに付く)。
    * ``bounce`` — tierc-v2: label gate が通した (``RETRY:`` / ``unsure:goal?``
      以外の) ``NEXT: human`` に Jev が actionable な ``LIKELY_NOT`` を出したとき、
      書いた本人へ 1 回だけ差し戻す。 ``RETRY:`` は必ず人へ届く。 ``[tierc_gate]
      mode = "enforce"`` が前提 (RETRY の記録を共有する)。 Takahito 承認
      2026-10-03 (D15 の追加承認、「すぐ運用に乗せて」)。

    :attr:`skip_naysayer_when_confirmed` は Decider が CONFIRMED を
    出したときに ``force_naysayer_only_on_explicit_human`` の Gemini
    相談を省く cost lever (§5)。 shadow / annotate / bounce のいずれ
    でも参照可能で、 default は False。

    :attr:`questions` は問いセット (T-decider-tierc-v2 msg-4380 Δ3)。 live の既定は
    ``tierc-v2`` (五ヶ条)、``tierc-v1`` は v1 replay 比較のために残す。 v2 では grey-zone
    gating (D18) は無く、``NEXT: human`` の対象ターンは全件 Lexora に送る。

    :attr:`rules_path` は**削除済み** (T-tierc-rules-source-in-spirrow-docs, Bohr msg-11809 §5)。
    六ヶ条の正本は spirrow-docs の ``main`` で、:attr:`source` から読む。設定に残っていると
    設定の読み込みが失敗する (= 起動を拒否する): ローカルファイルが使われていると思い込んだまま
    動かないため。pin: ``tests/test_tierc_rules_drift.py::TestLocalFileRetired``。

    :attr:`rules_snapshot_dir` は読み込んだルールの退避先 (T-decider-tierc-v2-all-escalations
    msg-4631 / 4633 / 5130)。未指定なら ``<data_dir>/decider/rules``
    (:func:`resolve_tierc_rules_snapshot_dir`)。起動のたびに ``<rules_sha256>.toml`` が無ければ
    保存される ∴ 文言を直して再起動しても、旧版の文言はここに残る。
    """

    mode: Literal["off", "shadow", "annotate", "bounce"] = "shadow"
    skip_naysayer_when_confirmed: bool = False
    questions: Literal["tierc-v1", "tierc-v2"] = "tierc-v2"
    rules_path: Path | None = None
    rules_snapshot_dir: Path | None = None
    source: DeciderTierCSourceConfig = Field(default_factory=lambda: DeciderTierCSourceConfig())
    etiquette: Literal["off", "shadow", "bounce"] = "off"
    """The question-etiquette second stage's mode (T-question-etiquette-obligations-and-jev,
    msg-12901 D-3b). ``off`` (the default) stops production use of the second stage; a bounce
    needs both this and :attr:`mode` to be ``bounce``
    (``tests/test_etiquette_table.py::test_row5_bounce_needs_both_modes``). A bounce is
    record-only for now: it writes the bounce text and record to the conductor log, posts nothing
    and sends nothing to the author, and the question still reaches the human
    (``tests/test_etiquette_hook.py::test_stage_wired_logs_bounce_record``; Bohr msg-14522)."""
    etiquette_tier: Literal["", "light", "heavy"] = ""
    """The Lexora tier the question-etiquette second stage runs on (T-question-etiquette-
    obligations-and-jev, Bohr msg-12903 D-3a', msg-12907 D-3a''). Empty (the default) means the
    second stage neither calibrates nor runs. Calibration and production read this one key; two
    processes can still load different snapshots of it, and what keeps a calibration on one tier
    from enabling production on another is the pass-record equality check in
    :func:`spirrow_mindwire.decider.etiquette_guard.check_before_send` (pinned by
    ``tests/test_etiquette_guard.py::test_each_condition_refuses``). The backend name is not
    configurable: it is looked up in
    :data:`spirrow_mindwire.decider.etiquette_backend.TIER_BACKENDS`."""

    @field_validator("rules_path")
    @classmethod
    def _rules_path_removed(cls, value: Path | None) -> Path | None:
        if value is not None:
            raise ValueError(
                "[decider.tierc].rules_path was removed: the six articles are read from "
                "spirrow-docs main ([decider.tierc.source]); delete the key "
                "(T-tierc-rules-source-in-spirrow-docs)"
            )
        return value


class DeciderConfig(_StrictModel):
    """``[decider]`` — Decider 全体 (v3.4 §3.4)。

    Fermi msg-4063/4066/4067 の re-scope に従い、step 1 では adapter /
    Conductor フックの配線は行わず、以下 config だけを追加する:

    * :attr:`mode` — Track B (一般フック §3.3.a) の運用モード。 3 値
      ``off | shadow | active`` (msg-3404 §2、D12)。 default は
      ``"off"`` — 既存設定は本 default で読め、環境の shadow への
      昇格は上位 config で個別に指示する。
    * :attr:`backend` — env ``MINDWIRE_DECIDER_BACKEND`` に相当する
      環境切替 (D4)。 TOML 上でも上書きできるようにする。 default
      ``"off"`` (adapter 未着地の間に mode を shadow に上げても
      backend=off ∴ evaluate は None を返し fail-open で通す — D20)。
    * :attr:`active_questions` — Track B active モードで実際に stop に
      効かせる問い (msg-3404 §2)。 default は Fermi の msg-3404 案の
      通り ``("handoff_valid", "made_progress")``。 Tier-C 問いは §3.3.b
      別フックのため本 list には入れない。
    * :attr:`thresholds` — 合成規則の閾値 (§3.4)。
    * :attr:`tierc` — Tier-C フックの運用モード (4 値、shadow 込み)。
    """

    mode: Literal["off", "shadow", "active"] = "off"
    backend: Literal["off", "lexora"] = "off"
    active_questions: tuple[str, ...] = ("handoff_valid", "made_progress")
    thresholds: DeciderThresholdsConfig = Field(default_factory=DeciderThresholdsConfig)
    tierc: DeciderTierCConfig = Field(default_factory=DeciderTierCConfig)


class TierCGateConfig(_StrictModel):
    """``[tierc_gate]`` — the Tier-C admission gate's acting mode (T-decider-conductor-hook 2e-1b).

    * ``off`` (default) — the gate runs compute-only inside the Decider hook, as before: nothing
      is written, nothing is bounced.
    * ``enforce`` — a role-authored ``NEXT: human`` that ``_route`` stopped at the human and that
      the gate bounces goes back to its author (one ``RETRY: <uuid>`` always reaches the human; a
      gate failure reaches the human). State lives in
      ``<data_dir>/state/tier_c_decisions_log.jsonl`` (:func:`resolve_tier_c_decisions_log_path`).
      See :mod:`spirrow_mindwire.conductor.tierc_gate`.

    Independent of ``[decider]``: the gate is deterministic and needs no Lexora backend.
    """

    mode: Literal["off", "enforce"] = "off"

    send_tier_c: bool = False
    """Send the structured ``tier_c`` field built from the body's control block with every post
    (T-tierc-declaration-structured-field PR-A, Bohr msg-12094 §C). Default off: switch it on only
    after Magickit's deploy is confirmed to accept the field and to identify the conductor's route
    (msg-12096 Obj-2-1 (b)). Routing does not read the field in PR-A; the body stays authoritative.
    Send records go to :func:`resolve_tier_c_send_log_path`."""


class NaysayerAttachConfig(_StrictModel):
    """``[naysayer_gating.attach]`` — attach the relevant code to the PR-gate prompt.

    Thread T-naysayer-reads-the-repo-read-only, Takahito's ruling msg-15778 (B: PR gate only;
    design review untouched) and Bohr's plan msg-15797. Off by default in the code; the switch
    lives in the host ``mindwire.toml``, and ``MINDWIRE_NAYSAYER_GATING__ATTACH__ENABLED``
    overrides it, so turning it on or off is one host edit with no promotion to ``main`` on the
    stopping path (msg-15796 Obj-26-3). Pinned by ``tests/test_naysayer_attach_config.py``:
    ``test_attach_is_off_by_default``, ``test_attach_read_from_toml`` and
    ``test_env_overrides_toml``.
    """

    enabled: bool = False
    """Attach code to PR-gate prompts. Env: ``MINDWIRE_NAYSAYER_GATING__ATTACH__ENABLED=true``."""


class NaysayerGatingConfig(_StrictModel):
    """PR-review debounce knobs (cost lever) for the Tier B naysayer gate.

    Default-off: with both knobs at their defaults the gate behaves exactly as before (a full
    Lexora/Gemini review on every fire). They trim *redundant re-reviews* — a PR averaged ~2.4
    naysayer reviews (max 13) because each implementer fix push re-fired a full review.
    """

    skip_if_head_unchanged: bool = False
    """Skip the (costly) Lexora review when the naysayer has already reviewed THIS exact head SHA
    (its last verdict review's ``commit_id`` == the PR head) — catches accidental / reflexive
    re-fires on an unchanged commit. The skip only re-posts a prior APPROVE; a prior
    REQUEST_CHANGES always gets a full re-review, because a re-posted RC carries no critique the
    implementer could act on (T-infra-failure-posts-empty-rc, PR #367). The CI gate still runs
    first, so a cached APPROVE never masks a current CI failure. Env:
    ``MINDWIRE_NAYSAYER_GATING__SKIP_IF_HEAD_UNCHANGED=true``."""

    max_review_rounds: int = Field(default=0, ge=0)
    """Cap on naysayer reviews per PR before escalating to the human (0 = disabled). When the
    naysayer has already submitted >= this many reviews on the PR, the gate short-circuits to a
    COMMENT — which routes the conductor to the human Tier-C (not back into the implementer fix
    loop) — instead of spending another Gemini review. Bounds the long re-review tail. Env:
    ``MINDWIRE_NAYSAYER_GATING__MAX_REVIEW_ROUNDS=4``."""

    final_check: bool = True
    """The post-cap final check (T-pr-gate-cap-final-closure-check, Takahito msg-12644 D-1..D-4).
    When the cap is reached and the author pushed a new head, the naysayer judges once whether
    the open blocking objections are fixed as their fix_min / fix_cut proposed: APPROVE, or a
    COMMENT that hands the PR to the human (Tier-C dispute). Acts only when
    ``max_review_rounds > 0``, ``shadow`` is false and the review outbox is wired; otherwise, and
    when false, the cap escalation is exactly as before. Env:
    ``MINDWIRE_NAYSAYER_GATING__FINAL_CHECK=false``."""

    review_max_tokens: int | None = Field(default=None, ge=1)
    """Output-token budget for the pass-1 review call (critique + VERDICT). ``None`` (the default)
    keeps the driver's built-in default. A reasoning-model reviewer spends part of this budget on
    reasoning, and a review that runs out ends ``finish_reason=length``, which the gate turns into a
    fail-closed REQUEST_CHANGES with no findings. Env:
    ``MINDWIRE_NAYSAYER_GATING__REVIEW_MAX_TOKENS=65536``."""

    review_login: str = "spirrowgames-ops"
    """The GitHub login the naysayer submits reviews under (T22 = ``spirrowgames-ops``); the
    head-unchanged / round-cap state counts only reviews by this login, so other reviewers (Copilot,
    the author) are not mistaken for the naysayer's own re-reviews."""

    shadow: bool = False
    """Shadow (observe-only) mode for the PR-gate debounce. When True the skip / cap decisions are
    computed and LOGGED (the counterfactual saving, surfaced on the outcome as
    ``would_skip_head_unchanged`` / ``would_cap``) but NOT acted on — the full Gemini review still
    runs, so behaviour and coverage are unchanged while the saving is measured. Set
    ``skip_if_head_unchanged`` / ``max_review_rounds`` to the policy you are evaluating, then read
    the logs before enforcing. Env: ``MINDWIRE_NAYSAYER_GATING__SHADOW=true``."""

    conditional_proceed: dict[str, str] = Field(default_factory=dict)
    """Per-project conditional proceed (T-naysayer-conditional-proceed-on-small-fixmin, msg-7960).

    ``{"spirrow-playproof" = "issuing"}`` shape: project → state. **This is approval-deciding
    state, not an observation**: the PR gate reads it to decide whether a PR may be approved.

    * key absent — the project never used conditional proceed: the PR gate is exactly as before.
    * ``issuing`` — the naysayer may hand a design to the implementer on conditions, and the PR
      gate checks every PR against the conditional go of its design thread; a PR whose
      ``Thread:`` line is missing or unreadable is not approved.
    * ``verify_only`` — stop issuing: the naysayer is no longer offered the conditional exit, but
      the PR gate checks exactly as under ``issuing``, so conditions already issued stay checked.
    * any other value — verified as ``issuing``/``verify_only`` are, never issued (fail-closed).

    **Never delete a key once it has been written.** To stop, set ``verify_only``. The gate holds
    no history of its own, so it cannot tell a deleted key from one never written; deleting it
    would silently drop the check on conditions already issued. This is an operating contract,
    not a mechanical guarantee. An unreadable config does not start the process at all.
    """

    attach: NaysayerAttachConfig = Field(default_factory=NaysayerAttachConfig)
    """``[naysayer_gating.attach]`` — the PR gate's code attachment (Takahito msg-15778, B)."""


class TurnGitConfig(_StrictModel):
    """``[turn.git]`` — the git-sync hook around a dispatched turn (ADR-2026-10-09-23 D7 / D8).

    ``sync = false`` (the default) builds no hook at all: the dispatcher runs exactly the git it
    ran before this table existed (INV-0). ``remote`` is the remote fetched from and pushed to;
    ``lfs = true`` adds ``git lfs pull`` on the thread branch. ``branch_override`` maps a
    thread id to the branch it already uses, so an in-flight thread keeps its name (D8); an
    override is still refused when it names the default branch or a protected branch.
    """

    sync: bool = False
    remote: str = Field(default="origin", min_length=1)
    lfs: bool = False
    branch_override: dict[str, str] = Field(default_factory=dict)


class TurnIsolationConfig(_StrictModel):
    """``[turn.isolation]`` — run the turn as a separate Windows user (ADR-2026-10-09-23 unit 2a,
    S7).

    ``user`` unset (the default) means no isolation: every turn runs exactly as it did before
    this table existed (D1). Set it to a local account (``mindwire-turn``) or a domain-qualified
    name. The account's password is never configured here: the launcher reads it from the owner's
    Credential Manager (``mindwire/turn-user``). See :mod:`spirrow_mindwire.turn_isolation`.
    """

    user: str | None = Field(default=None, min_length=1)


class TurnRelayConfig(_StrictModel):
    """``[turn.relay]`` — design W's relay report tool (T-role-sessions-relay-w).

    ``enabled = false`` (the default) means the tool is not attached to any session
    (``tests/test_relay_wiring.py::test_spawn_attaches_relay_only_when_enabled_for_persona``).
    There is no relay credential: the tool posts over the daemon's existing Magickit connection
    (design v0.12, msg-13933). Turning it on is the enablement HUMAN-TASK of design v0.12 (X's
    deploy, C5, ``relay_reference_authorizers``, the two remaining checks). ``personas`` is the
    closed set of personas the tool is offered to; widening it is a human decision (msg-13559
    DECIDED).
    """

    enabled: bool = False
    personas: tuple[str, ...] = ("Bohr",)


class TurnConfig(_StrictModel):
    """``[turn]`` — per-turn hooks: ``[turn.git]``, ``[turn.isolation]`` and ``[turn.relay]``."""

    git: TurnGitConfig = Field(default_factory=TurnGitConfig)
    isolation: TurnIsolationConfig = Field(default_factory=TurnIsolationConfig)
    relay: TurnRelayConfig = Field(default_factory=TurnRelayConfig)


EXECUTOR_CAPABILITY_WILDCARD = "*"
"""The capability only the implicit ledger may carry (ADR-2026-10-09-23 §7 (d))."""


EXECUTOR_HTTP_NAME_PATTERN = r"[A-Za-z0-9][A-Za-z0-9._-]{0,62}"
"""The executor names that may appear as a path segment of Magickit's report URL.

A conservative hostname-style subset: it starts with a letter or digit (so ``.`` and ``..`` —
dot segments an HTTP client would normalise away — can never match) and holds no ``/``, ``?``,
``#``, ``%`` or space, so the name cannot change the request target. Pinned by
``tests/test_executor_report_http.py::test_http_port_refuses_a_name_that_changes_the_url`` and
``tests/test_executor_pool_config.py::test_executor_local_name_must_fit_the_url_with_a_magickit_url``.
"""
_EXECUTOR_HTTP_NAME_RE = re.compile(EXECUTOR_HTTP_NAME_PATTERN)


def executor_name_fits_url(name: str) -> bool:
    """True when ``name`` matches :data:`EXECUTOR_HTTP_NAME_PATTERN` in full."""
    return _EXECUTOR_HTTP_NAME_RE.fullmatch(name) is not None


_URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.\-]*://)[^/?#\s]*@")


def redact_url_userinfo(text: str) -> str:
    """``text`` with the userinfo of every ``scheme://user:pass@`` replaced by ``***``.

    For diagnostics only (exception text, log lines): a password in a URL never reaches an alert.
    Pinned by
    ``tests/test_executor_report_http.py::test_http_port_failure_text_carries_no_url_credentials``.
    """
    return _URL_USERINFO_RE.sub(r"\1***@", text)


def validate_http_root(value: str | None, *, key: str) -> str | None:
    """``value`` when it is an absolute ``http(s)`` root an HTTP client can reach, else raise.

    Parsed with :class:`httpx.URL`, the parser the HTTP adapters use, so a value it would refuse
    at request time (e.g. a non-numeric port) is refused at load instead. On top of that parser
    it refuses an explicit port outside ``1..65535`` (``httpx`` parses any digits), a query or a
    fragment, and userinfo (``user:pass@``): credentials do not belong in this root, and a
    refusal never echoes a value that contains ``@``. Pinned by
    ``tests/test_executor_pool_config.py::test_magickit_url_must_be_a_plain_http_root``.
    """
    if value is None:
        return None
    import httpx  # local import: config stays importable without touching the HTTP stack

    # A value with ``@`` may carry a password the redaction pattern does not recognise (one
    # holding ``/``, say), so it is never echoed, nor is the parser's text about it.
    carries_at = "@" in value
    shown = "(value not shown: it contains '@')" if carries_at else repr(value)
    try:
        url = httpx.URL(value)
        port = url.port  # a malformed port raises here or in the constructor
    except (httpx.InvalidURL, ValueError, TypeError) as exc:
        detail = "" if carries_at else f": {redact_url_userinfo(str(exc))}"
        raise ValueError(f"{key} = {shown} is not a valid URL{detail}") from None
    if url.scheme not in {"http", "https"} or not url.host:
        raise ValueError(f"{key} = {shown} must be an absolute http(s) URL")
    authority = value.split("://", 1)[1].split("/", 1)[0]
    if url.userinfo or "@" in authority:
        raise ValueError(f"{key} = {shown} must not carry userinfo (user:password@)")
    if port is not None and not 1 <= port <= 65535:
        raise ValueError(f"{key} = {shown} has port {port}, outside 1..65535")
    if url.query or url.fragment or "?" in value or "#" in value:
        raise ValueError(f"{key} = {shown} must not carry a query or a fragment")
    return value


class ExecutorConfig(_StrictModel):
    """One ``[executors.<name>]`` row — the static ledger (ADR-2026-10-09-23 D2 / §2.2).

    The ledger holds only the static definition: ``capabilities``, ``slots``, the ``projects``
    the executor serves, and ``wol``. Clone paths are not here — they live in the executor's own
    local config (§2.2: "台帳は project 名しか知らない").

    ``transport = "remote"`` is read since unit 4c-2. A remote row needs
    ``[executor_pool].magickit_url`` (the executor's dynamic report is read from there), and its
    ``projects`` must hold exactly one project — Magickit's report carries one ``free_slots`` per
    executor, so it can only describe one project's free capacity (thread T-adr23-unit4-...,
    msg-12450 §2 / msg-12452 §2). A remote row is dropped from
    the ledger with a warning when it names several distinct projects
    (:func:`spirrow_mindwire.executor_pool.ledger.build_ledger`); a row with no project at all is
    refused at load (``projects`` has ``min_length=1``).
    Selecting a remote executor creates no request in 4c-2: the local gate refuses that turn
    (:mod:`spirrow_mindwire.executor_pool.local_gate`). Pinned by
    ``tests/test_executor_pool_config.py::test_remote_row_is_read_with_a_magickit_url``.
    """

    transport: Literal["local", "remote"] = "local"
    capabilities: tuple[str, ...] = ()
    slots: int = Field(default=1, ge=1)
    projects: tuple[str, ...] = Field(min_length=1)
    wol: str | None = Field(default=None, min_length=1)

    @field_validator("capabilities")
    @classmethod
    def _no_wildcard(cls, v: tuple[str, ...]) -> tuple[str, ...]:
        if EXECUTOR_CAPABILITY_WILDCARD in v:
            raise ValueError(
                "capability '*' is reserved for the implicit ledger and is refused in an "
                "explicit [executors] table (ADR-2026-10-09-23 §7 (d))"
            )
        if any(not c for c in v):
            raise ValueError("capabilities must not contain an empty string")
        return v


class ExecutorPoolConfig(_StrictModel):
    """``[executor_pool]`` — the timing knobs the executor ledger needs.

    Every value is an open number of ADR-2026-10-09-23 §5 ("計測してから決める"), so none has a
    default: when ``[executors]`` is set, all three are required (checked by
    :class:`MindwireSettings`), and an unset value is a config error rather than a number made up
    in code. Without ``[executors]`` they are unused (INV-0).
    """

    # A refused ``magickit_url`` is not echoed back by pydantic (it could carry ``user:pass@``).
    # Pinned by tests/test_executor_pool_config.py::
    #   test_magickit_url_refusal_does_not_echo_credentials
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    liveness_ttl_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    offline_park_after_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    version_match_park_after_s: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    magickit_url: str | None = Field(default=None, min_length=1)
    """Magickit's HTTP root (the part before ``/v1``), where the Conductor reads the remote
    executors' dynamic reports. Required when the ledger has a ``transport = "remote"`` row;
    unused otherwise (INV-0)."""
    executor_recover: StrictBool = False
    """Whether the sweep runs ``mindwire executor-recover`` before any launch (4c-3b; msg-12681
    §3a, msg-12683 Obj-24-1). A ledger with a ``transport = "remote"`` row is refused at load
    unless this is ``true``, so a run whose exit was never confirmed cannot be followed by a
    launch on another machine. Pinned by tests/test_executor_pool_config.py::
    test_remote_row_without_executor_recover_is_refused. Default off (INV-0). Strict: only the TOML
    literals true/false, the same reading as deploy/lib/ExecutorRecoverGate.ps1 (thread msg-13988
    advisory 1); pinned by tests/test_executor_pool_config.py::
    test_executor_recover_reads_like_the_sweep."""

    @field_validator("magickit_url")
    @classmethod
    def _magickit_url_is_http_root(cls, v: str | None) -> str | None:
        return validate_http_root(v, key="[executor_pool].magickit_url")


class ExecutorLocalConfig(_StrictModel):
    """``[executor_local]`` — this machine's own settings as an executor (ADR-2026-10-09-23 §2.2).

    §2.2 gives the executor-local config exactly two things: the executor's own name and the
    project -> clone mapping. The clones are never named as paths here: every clone the executor
    inspects or runs a turn in is a pooled slot ``<loop.slots_root>/<repo>/slot-NN`` (design v1 §5,
    thread T-adr23-unit4-remote-executors-voxel-dev-and-proof-dev), so a person's own working
    clone on the same machine can never be inspected, retreated or handed a turn. ``projects``
    therefore maps a project to the repo directory *name* under ``slots_root``; a value that is
    not one plain path component is refused at load. Pinned by
    ``tests/test_executor_tick_config.py::test_repo_name_must_stay_under_slots_root``. The name
    check is lexical; the filesystem side (a repo or slot directory that is a link resolving
    outside the pool) is refused at inspection time, see
    :func:`spirrow_mindwire.executor_pool.executor_report.inspect_project`.

    Absent (the default) means this host is not an executor and ``mindwire executor-tick`` does
    nothing (INV-0).
    """

    # Same as ExecutorPoolConfig: a refused ``magickit_url`` is not echoed back. Pinned by
    # tests/test_executor_pool_config.py::test_magickit_url_refusal_does_not_echo_credentials
    model_config = ConfigDict(extra="forbid", hide_input_in_errors=True)

    name: str = Field(min_length=1)
    projects: dict[str, str] = Field(min_length=1)
    magickit_url: str | None = Field(default=None, min_length=1)
    """Magickit's HTTP root (the part before ``/v1``) the dynamic report is sent to. Absent (the
    default) keeps the report on stdout exactly as in unit 4b (INV-0); set, the report goes to
    ``PUT /v1/executor-pool/executors/<name>/report`` and ``projects`` must then hold exactly one
    project (:class:`spirrow_mindwire.executor_pool.report_http.HttpReportPort`)."""

    @field_validator("magickit_url")
    @classmethod
    def _magickit_url_is_http_root(cls, v: str | None) -> str | None:
        return validate_http_root(v, key="[executor_local].magickit_url")

    @model_validator(mode="after")
    def _name_fits_the_report_url(self) -> Self:
        if self.magickit_url is not None and not executor_name_fits_url(self.name):
            raise ValueError(
                f"[executor_local].name = {self.name!r} cannot be sent to Magickit: with "
                f"magickit_url set the name must match {EXECUTOR_HTTP_NAME_PATTERN} (it is a "
                "path segment of the report URL)"
            )
        return self

    @field_validator("projects")
    @classmethod
    def _repo_names_stay_under_slots_root(cls, v: dict[str, str]) -> dict[str, str]:
        for project, repo in v.items():
            if not project:
                raise ValueError("[executor_local].projects has an empty project name")
            if (
                not repo
                or repo in {".", ".."}
                or any(ch in repo for ch in "/\\:")
                or repo != repo.strip()
            ):
                raise ValueError(
                    f"[executor_local].projects[{project!r}] = {repo!r} is not a plain repo "
                    "directory name: executor clones live only under loop.slots_root "
                    "(ADR-2026-10-09-23 §2.2, unit 4 design v1 §5)"
                )
        return v


class ModelPolicyConfig(_StrictModel):
    """``[model_policy]`` — the per-turn ``--model`` allow-list (T-spawn-via-claude-bg PR-A).

    Read by :func:`spirrow_mindwire.conductor.model_policy.choose_model`. Opus is the default; the
    lists below only ever *narrow* when Sonnet may be used (msg-6788: the Sonnet conditions are a
    closed allow-list). Every glob is matched against a repo-relative, ``/``-separated path; ``**``
    spans directories, ``*`` and ``?`` do not.
    """

    opus_model: str = "claude-opus-5-5"
    sonnet_model: str = "claude-sonnet-5-5"

    sonnet_forbidden_paths: tuple[str, ...] = (
        "src/spirrow_mindwire/conductor/head_skip.py",
        "src/spirrow_mindwire/conductor/handoff.py",
        "src/spirrow_mindwire/conductor/stand_down.py",
        "src/spirrow_mindwire/conductor/parked_lane.py",
        "src/spirrow_mindwire/pr_review_sweep/**",
        "scripts/head_skip_decide.py",
        "scripts/parked_humans.py",
        "scripts/pr_review_sweep_*",
        "deploy/**/*sweep*",
    )
    """C3: a planned file matching any of these forces Opus (Conductor state-transition code:
    head_skip / handoff / sweep / stand_down / parked — msg-6788 condition 3, msg-6810 C3).
    C3 matches case-insensitively, so ``*sweep*`` also covers ``SweepFairness.ps1``."""

    docs_config_globs: tuple[str, ...] = (
        "docs/**",
        "spec/**",
        "tests/**",
        "**/*.md",
        "**/*.toml",
        "**/*.toml.example",
        "**/*.json.example",
        "**/*.yaml",
        "**/*.yml",
    )
    """C1 ``docs-config``: every planned file must match one of these (docs / config / tests)."""

    revision_markers: tuple[str, ...] = ("仕様の誤り", "訂正", "revised", "supersede")
    """C5: fixed substrings (case-insensitive) that mark a design whose instructions were
    revised. A hit only ever pushes the turn to Opus."""

    recent_window: int = Field(default=10, ge=1)
    """C4a: how many of the thread's most recent messages the caller scans for REQUEST_CHANGES /
    no-progress / malformed handoff."""

    @field_validator(
        "opus_model",
        "sonnet_model",
        "sonnet_forbidden_paths",
        "docs_config_globs",
        "revision_markers",
    )
    @classmethod
    def _no_blank_entries(cls, v: str | tuple[str, ...]) -> str | tuple[str, ...]:
        entries = (v,) if isinstance(v, str) else v
        if any(not e.strip() for e in entries):
            raise ValueError("blank entries are not allowed")
        return v


class MindwireSettings(BaseSettings):
    """Top-level MindWire configuration.

    Construct via :func:`load_settings`; direct ``MindwireSettings()``
    skips TOML loading and only honours defaults + env vars.
    """

    model_config = SettingsConfigDict(
        env_prefix="MINDWIRE_",
        env_nested_delimiter="__",
        extra="forbid",
    )

    schema_version: int = CONFIG_SCHEMA_VERSION
    paths: PathsConfig = Field(default_factory=PathsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    watcher: WatcherConfig = Field(default_factory=WatcherConfig)
    claude_code: ClaudeCodeConfig = Field(default_factory=ClaudeCodeConfig)
    phanthand: PhanthandConfig = Field(default_factory=PhanthandConfig)
    mcp_server: MCPServerConfig = Field(default_factory=MCPServerConfig)
    loop: Stage3LoopConfig = Field(default_factory=Stage3LoopConfig)
    conductor: ConductorConfig = Field(default_factory=ConductorConfig)
    naysayer_gating: NaysayerGatingConfig = Field(default_factory=NaysayerGatingConfig)
    decider: DeciderConfig = Field(default_factory=DeciderConfig)
    tierc_gate: TierCGateConfig = Field(default_factory=TierCGateConfig)
    turn: TurnConfig = Field(default_factory=TurnConfig)
    model_policy: ModelPolicyConfig = Field(default_factory=ModelPolicyConfig)
    executors: dict[str, ExecutorConfig] = Field(default_factory=dict)
    executor_pool: ExecutorPoolConfig = Field(default_factory=ExecutorPoolConfig)
    executor_local: ExecutorLocalConfig | None = None

    @model_validator(mode="after")
    def _validate_executor_local(self) -> Self:
        if self.executor_local is not None and self.loop.slots_root is None:
            raise ValueError(
                "[executor_local] is set, so loop.slots_root must be set: executor clones live "
                "only under slots_root (ADR-2026-10-09-23 §2.2, unit 4 design v1 §5)"
            )
        return self

    @model_validator(mode="after")
    def _validate_executor_ledger(self) -> Self:
        if not self.executors:
            return self
        locals_ = [n for n, e in self.executors.items() if e.transport == "local"]
        if len(locals_) > 1:
            raise ValueError(
                f"[executors] may declare at most one transport='local' executor, got {locals_}"
            )
        pool = self.executor_pool
        missing = [
            k
            for k in ("liveness_ttl_s", "offline_park_after_s", "version_match_park_after_s")
            if getattr(pool, k) is None
        ]
        if missing:
            raise ValueError(
                f"[executors] is set, so [executor_pool] must set {missing}: these are open "
                "numbers of ADR-2026-10-09-23 §5 and have no built-in default"
            )
        remotes = [n for n, e in self.executors.items() if e.transport == "remote"]
        if remotes and pool.magickit_url is None:
            raise ValueError(
                f"[executors] has transport='remote' rows {remotes}, so "
                "[executor_pool].magickit_url must be set: their reports are read from Magickit"
            )
        if remotes and not pool.executor_recover:
            # No setting value is echoed (msg-12683 Obj-24-1): only the rule and the key.
            raise ValueError(
                "[executors] has a transport='remote' row, so [executor_pool].executor_recover "
                "must be true: a remote run whose exit was not confirmed must hold every launch"
            )
        return self

    @field_validator("schema_version")
    @classmethod
    def _validate_schema_version(cls, v: int) -> int:
        if v != CONFIG_SCHEMA_VERSION:
            raise ValueError(
                f"Unsupported config schema_version={v}; this MindWire build "
                f"requires schema_version={CONFIG_SCHEMA_VERSION}. "
                "Migrate the config or pin a compatible MindWire version."
            )
        return v


TIER_C_DECISIONS_LOG_FILENAME = "tier_c_decisions_log.jsonl"
"""The admission gate's single append-only log under ``<data_dir>/state/`` (2e-1b, msg-5141)."""


def resolve_tier_c_decisions_log_path(settings: MindwireSettings) -> Path:
    """``<data_dir>/state/tier_c_decisions_log.jsonl`` — the enforced gate's log and RETRY store,
    and the §2.6 decision log the conductor writes ``DECIDED:`` / ``DEFERRED:`` lines to (U4a)."""
    return settings.paths.data_dir / "state" / TIER_C_DECISIONS_LOG_FILENAME


TIER_C_SEND_LOG_FILENAME = "tier_c_send_log.jsonl"
"""The gateway's msg_id-keyed ``tier_c`` send records (T-tierc-declaration-structured-field)."""


def resolve_tier_c_send_log_path(settings: MindwireSettings) -> Path:
    """``<data_dir>/state/tier_c_send_log.jsonl`` — one row per successful post whose control
    block said something about Tier-C: ``sent`` / ``flag_off`` / ``field_skipped:<reason>``."""
    return settings.paths.data_dir / "state" / TIER_C_SEND_LOG_FILENAME


CONTINUATION_LEDGER_FILENAME = "continuation_ledger.jsonl"
"""The D-3 continuation ledger under ``<data_dir>/state/`` (self-continuation PR-2)."""


def resolve_continuation_ledger_path(settings: MindwireSettings) -> Path:
    """``<data_dir>/state/continuation_ledger.jsonl`` — the D-3 continuation ledger the conductor
    writes and ``mindwire continue-report`` reads (T-implementer-self-continuation PR-2)."""
    return settings.paths.data_dir / "state" / CONTINUATION_LEDGER_FILENAME


def resolve_turn_ref_snapshot_dir(settings: MindwireSettings) -> Path:
    """``<data_dir>/state/turn_ref_snapshots`` — the ref state each implementer launch started
    from (T-check-pushed-misreads-narrow-fetch-refspec-and-stale-branches D-2' 1); written by the
    dispatcher, read by the CONTINUE clone check (:mod:`spirrow_mindwire.turn_ref_snapshot`)."""
    from .turn_ref_snapshot import SNAPSHOT_DIRNAME

    return settings.paths.data_dir / "state" / SNAPSHOT_DIRNAME


CLONE_RETREAT_LOG_FILENAME = "clone-retreats.jsonl"
"""The clone-retreat record under ``<data_dir>/state/`` (T-dirty-clone-wip-retreat PR-1b)."""


def resolve_clone_retreat_log_path(settings: MindwireSettings) -> Path:
    """``<data_dir>/state/clone-retreats.jsonl`` — written by ``mindwire clone-retreat`` (the
    wrapper passes ``--state-dir <data_dir>/state``), read by the conductor for the next implementer
    turn's prompt (see :mod:`spirrow_mindwire.clone_retreat_log`)."""
    return settings.paths.data_dir / "state" / CLONE_RETREAT_LOG_FILENAME


def resolve_thread_references_index_path(settings: MindwireSettings) -> Path:
    """``<data_dir>/state/thread-references-index.json`` — written once per tick by
    ``scripts/thread_references.py`` (the sweep passes ``--state-dir <data_dir>/state``), read by
    the conductor for the D-2 references block (T-thread-relations-unused-so-parallel-rule-...)."""
    return settings.paths.data_dir / "state" / "thread-references-index.json"


TIERC_ANNOTATIONS_FILENAME = "tierc_annotations.jsonl"
"""The Jev annotation log under ``<data_dir>/state/`` (2e-2). The sweep reads the same path."""


def resolve_tierc_annotations_path(settings: MindwireSettings) -> Path:
    """``<data_dir>/state/tierc_annotations.jsonl`` — the Jev annotation lines the digest shows
    under ``[decider.tierc] mode = "annotate" | "bounce"`` (T-decider-conductor-hook 2e-2)."""
    return settings.paths.data_dir / "state" / TIERC_ANNOTATIONS_FILENAME


TIERC_RULES_FILENAME = "tierc_rules.toml"
"""The name of the retired local Tier-C rules file under ``<data_dir>/config/``. It is never read
(T-tierc-rules-source-in-spirrow-docs, Bohr msg-11809 §5); the Conductor only says so at start
when one is still there."""


def resolve_tierc_docs_clone(settings: MindwireSettings) -> Path:
    """``[decider.tierc.source].docs_clone`` when set (``expanduser`` applied), else
    ``<data_dir>/spirrow-docs-ro`` — the read-only spirrow-docs clone (Bohr msg-11809 §3)."""
    configured = settings.decider.tierc.source.docs_clone
    if configured is not None:
        return configured.expanduser()
    return settings.paths.data_dir / "spirrow-docs-ro"


def resolve_tierc_rules_snapshot_dir(settings: MindwireSettings) -> Path:
    """``[decider.tierc].rules_snapshot_dir`` when set (``expanduser`` applied), else
    ``<data_dir>/decider/rules`` — where the live Decider saves the rules bytes it loaded, keyed
    by ``rules_sha256`` (msg-4631 / 4633 / 5130)."""
    configured = settings.decider.tierc.rules_snapshot_dir
    if configured is not None:
        return configured.expanduser()
    return settings.paths.data_dir / "decider" / "rules"


def _default_config_path() -> Path:
    """Resolve the default ``mindwire.toml`` path.

    Honours ``MINDWIRE_PATHS__DATA_DIR`` so the data root can be moved
    without editing TOML.

    Note on env / TOML interaction: ``MINDWIRE_PATHS__DATA_DIR``
    relocates the *whole* data root, which means TOML lookup also moves
    to ``$MINDWIRE_PATHS__DATA_DIR/config/mindwire.toml``. If you need
    to keep TOML at one path while pointing the data root somewhere
    else, pass ``config_path`` to :func:`load_settings` directly.

    Only ``expanduser()`` is applied; shell-style ``${VAR}`` expansion
    is not performed.
    """

    env_data_dir = os.environ.get("MINDWIRE_PATHS__DATA_DIR")
    data_dir = Path(env_data_dir).expanduser() if env_data_dir else DEFAULT_DATA_DIR
    return data_dir / "config" / "mindwire.toml"


def load_settings(config_path: Path | None = None) -> MindwireSettings:
    """Load :class:`MindwireSettings` with defaults < TOML < env vars.

    A missing TOML file is not an error — defaults plus env vars are
    used (zero-config startup).
    """

    resolved_path = config_path if config_path is not None else _default_config_path()

    if not resolved_path.is_file():
        return _settings_without_url_credentials(MindwireSettings)

    toml_path = resolved_path

    # pydantic-settings v2's ``TomlConfigSettingsSource`` reads ``toml_file``
    # at class-definition time, so we subclass per call to scope the path
    # to this load. The instance returned is ``isinstance(MindwireSettings,
    # ...)`` so external callers see the declared return type unchanged.
    class _ScopedSettings(MindwireSettings):
        @classmethod
        def settings_customise_sources(
            cls,
            settings_cls: type[BaseSettings],
            init_settings: PydanticBaseSettingsSource,
            env_settings: PydanticBaseSettingsSource,
            dotenv_settings: PydanticBaseSettingsSource,
            file_secret_settings: PydanticBaseSettingsSource,
        ) -> tuple[PydanticBaseSettingsSource, ...]:
            return (
                init_settings,
                env_settings,
                TomlConfigSettingsSource(settings_cls, toml_file=toml_path),
                file_secret_settings,
            )

    return _settings_without_url_credentials(_ScopedSettings)


def _settings_without_url_credentials(factory: Callable[[], MindwireSettings]) -> MindwireSettings:
    """``factory()``, but a refusal whose input may hold a URL credential echoes no input.

    pydantic echoes a refused field's input in the error text, abbreviated when it is long, and
    the sub-models' own ``hide_input_in_errors`` does not reach a load through
    :class:`MindwireSettings`. Redacting that text is not enough: the abbreviation can drop the
    ``@`` that ends ``scheme://user:pass@`` and leave the password where no pattern recognises it.
    So the decision is made on the *full* inputs (``exc.errors()`` does not abbreviate): when any
    of them contains ``@``, the error is re-raised as a plain :class:`ValueError` listing only each
    error's location and (redacted) message, with no input at all. Every other error is raised
    unchanged. Pinned by ``tests/test_executor_pool_config.py::`` tests
    ``test_magickit_url_refusal_through_load_does_not_echo_credentials`` and
    ``test_long_credential_url_refusal_through_load_echoes_no_password``.
    """
    try:
        return factory()
    except ValidationError as exc:
        errors = exc.errors(include_url=False)
        if not any("@" in repr(err.get("input")) for err in errors):
            raise
        lines = [f"{len(errors)} validation error(s) for {exc.title} (input not shown)"]
        for err in errors:
            loc = ".".join(str(part) for part in err.get("loc", ()))
            lines.append(f"{loc}\n  {redact_url_userinfo(str(err.get('msg', '')))}")
        raise ValueError("\n".join(lines)) from None


__all__ = [
    "CONFIG_SCHEMA_VERSION",
    "DEFAULT_DATA_DIR",
    "TIERC_ANNOTATIONS_FILENAME",
    "TIERC_RULES_FILENAME",
    "TIER_C_DECISIONS_LOG_FILENAME",
    "ClaudeCodeConfig",
    "ConductorConfig",
    "DeciderConfig",
    "DeciderThresholdsConfig",
    "DeciderTierCConfig",
    "ExtraMCPServerConfig",
    "LoggingConfig",
    "LoopWatchConfig",
    "MCPServerConfig",
    "MindwireSettings",
    "NaysayerGatingConfig",
    "PathsConfig",
    "PhanthandConfig",
    "Stage3LoopConfig",
    "TierCGateConfig",
    "TurnConfig",
    "TurnGitConfig",
    "TurnIsolationConfig",
    "WatcherConfig",
    "load_settings",
    "resolve_tier_c_decisions_log_path",
    "resolve_tierc_annotations_path",
    "resolve_tierc_docs_clone",
    "resolve_tierc_rules_snapshot_dir",
]
