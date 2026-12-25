"""T11 — ``ClaudeCodeSdkAdapter`` (ADR-2026-05-21-06 §3.1 RoleAdapter).

A stateful adapter that runs one role on one thread via a **persistent**
Claude Agent SDK session (:class:`claude_agent_sdk.ClaudeSDKClient`):
``spawn`` connects a client, ``deliver_event`` drives one query→reply
round-trip, ``halt`` disconnects, ``health`` reports the session state.

This is a **new** implementation per ADR-06 §6 — the Phase 0
``claude_code/`` package was a *stateless single-invoke* model
(``invoke_claude_code`` = one fresh ``query()`` per trigger). Only its
SDK glue is reused as knowledge (``ClaudeAgentOptions`` construction,
``tools=[]`` fail-closed, message-stream draining); the session
lifecycle is the ADR-06 §I8 model.

Reply mechanism (Phase 1, design choice — flagged for review): the
adapter wraps the SDK turn's final assistant text into a
:class:`~spirrow_mindwire.value_objects.ReplyDraft` and emits it via
``SpawnContext.on_reply``. A dedicated ``write_reply`` MCP tool (the
Phase 0 protocol) is deferred to Phase 2 if structured/explicit replies
are needed.

Failures map to the §3.4 Port exception catalog via adapter-specific
subclasses (:class:`ClaudeCodeSdkSpawnError` etc.); the failure code is
stored on ``HealthStatus.error.code`` (``adapter.*`` namespace, §3.4
Option (i)), never duplicated into ``HealthStatus.details`` (I2).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Protocol

from claude_agent_sdk import (
    AssistantMessage,
    ClaudeAgentOptions,
    ClaudeSDKClient,
    PermissionResultAllow,
    PermissionResultDeny,
    RateLimitEvent,
    ResultMessage,
    SystemMessage,
    TextBlock,
    ToolPermissionContext,
)

from ..claude_code.tools.deploy_facts_server import (
    DEPLOY_FACTS_ALLOWED_TOOLS,
    DEPLOY_FACTS_SERVER_NAME,
    DeployFactsSources,
    build_deploy_facts_mcp_server,
)
from ..claude_code.tools.readonly_server import (
    READONLY_ALLOWED_TOOLS,
    READONLY_SERVER_NAME,
    build_readonly_mcp_server,
)
from ..claude_code.tools.relay_server import (
    RELAY_ALLOWED_TOOLS,
    RELAY_SERVER_NAME,
    RelayTool,
    RelayTurn,
    build_relay_binding,
    mcp_relay_post,
)
from ..conductor.handoff import build_handoff_protocol_block
from ..config import TurnRelayConfig
from ..dispatcher.event_log import cc_session_uuid_event, spawn_ready_event
from ..exceptions import (
    AdapterDeliveryError,
    AdapterHaltError,
    AdapterHealthError,
    AdapterSpawnError,
    AdapterSpawnTimeoutError,
)
from ..gh_write_guard import P1_PROMPT_BLOCK
from ..magickit.client import McpToolCaller
from ..obligations import ObligationsManifest
from ..ports import SpawnContext
from ..question_etiquette import QuestionEtiquette, join_prompt
from ..thread_context import build_turn_prompt
from ..ulid_util import new_ulid
from ..value_objects import (
    Capability,
    ChatroomEvent,
    ErrorInfo,
    Event,
    EventType,
    HealthStatus,
    ReplyDraft,
    Role,
    SessionHandle,
    SessionState,
    ThreadRef,
)
from ._cli_selection import cli_selection_kwargs
from ._command_line import check_command_line, system_prompt_file
from ._connect_budget import (
    DEFAULT_CONNECT_TIMEOUT_SECONDS,
    SdkConnectTimeoutError,
    connect_bounded,
)
from ._env_scrub import scrubbed_secret_env
from ._quota_telemetry import QuotaTelemetry, quota_telemetry_from_env
from ._sdk_result import (
    SdkIsErrorSignal,
    capture_is_error_detail,
    emit_sdk_error_marker,
)
from ._session_isolation import session_isolation_kwargs
from ._turn_telemetry import (
    TurnTelemetryState,
    log_context_usage,
    log_prompt,
    precompact_hooks,
)

logger = logging.getLogger(__name__)

# A session that is halting or terminal (ADR-06 §4 I8). For these states
# halt() is an idempotent no-op, and deliver_event is rejected (no query()
# may race halt()'s interrupt/disconnect; I8 shutdown is one-way).
_SHUTDOWN_STATES: frozenset[SessionState] = frozenset(
    {SessionState.HALTING, SessionState.HALTED, SessionState.FAILED}
)

_BASE_SYSTEM_PROMPT = """\
You are an AI agent participating in a Spirrow MindWire ChatRoom thread \
between multiple agents. Each turn you receive the latest message in the \
thread together with the role you are playing. Respond to that message in \
your assigned role. Your entire response is posted verbatim to the thread \
as your reply, so reply directly with the message body — no preamble, no \
tool calls, no meta-commentary.
"""

# In the Stage 3 loop this adapter plays the proposer (the read-only Stage3ProposerAdapter), so it
# carries the proposer handoff guidance. The conductor reads the trailing NEXT: line to chain the
# design loop (PR-2b-1); the block is advisory — the conductor's routing guards are the enforcement.
# P-1 (T-real-infra-values-egress-from-agent-context msg-9297 §2 / msg-9299 §1): the proposer has
# no Bash, but it writes the specs that tell the implementer how to issue gh writes.
# T-thread-relations-unused-so-parallel-rule-cannot-be-checked D-1 (Bohr msg-9729, approved by the
# human in msg-9691): the proposer's thread-opening step. The proposer cannot write to the chatroom,
# so the step binds what it writes when it proposes a new thread. Candidates come from what the turn
# can see (the cross-thread references block and the thread itself), never from asking a person to
# search; ``Related: none`` only after those candidates were checked.
THREAD_OPEN_REFERENCES_BLOCK = """\
Thread-opening references: when you propose opening a new thread (including a follow-up thread), \
declare its references to open threads of the same project for `references_threads`. Draw the \
candidates yourself from the cross-thread references block of this turn and from the threads named \
in this thread, and list the ones that apply. Write `Related: none` only when you checked those \
candidates and none applies; if you could not check, say so and do not write `Related: none`. A \
reference can also be added later, in any message of either thread.
"""

_DEFAULT_SYSTEM_PROMPT = (
    f"{_BASE_SYSTEM_PROMPT}\n{P1_PROMPT_BLOCK}\n{THREAD_OPEN_REFERENCES_BLOCK}\n"
    f"{build_handoff_protocol_block(Role.PROPOSER)}"
)


class _SdkClient(Protocol):
    """Structural view of the SDK session methods the adapter drives.

    Satisfied by :class:`claude_agent_sdk.ClaudeSDKClient`; tests inject a
    fake with the same shape via ``client_factory``.
    """

    async def connect(self) -> None: ...

    async def query(self, prompt: str) -> None: ...

    def receive_response(self) -> AsyncIterator[Any]: ...

    async def interrupt(self) -> None: ...

    async def disconnect(self) -> None: ...


def _default_client_factory(options: Any) -> _SdkClient:
    client: _SdkClient = ClaudeSDKClient(options=options)
    return client


@dataclass
class _Session:
    """Per-``SessionHandle`` adapter state (keyed by handle identity, I2)."""

    client: _SdkClient
    ctx: SpawnContext
    own_role: Role
    state: SessionState
    last_active_at: datetime
    # D-1' turn telemetry (T-implementer-context-drop-unexplained): the in-flight trigger id the
    # PreCompact hook reads, and the session's cumulative prompt bytes. Required (no default):
    # ``spawn`` is the only constructor and always passes the instance its PreCompact hook holds.
    telemetry: TurnTelemetryState
    # The exact ``ClaudeAgentOptions`` instance passed to the SDK client on
    # spawn — kept so :meth:`ClaudeCodeSdkAdapter.source_marker_options` can
    # hand the harness that same object (msg-834 §2 (a)). ``Any`` typing so
    # the dataclass file need not import the SDK type where it is already
    # imported at module scope; the runtime value is a real
    # ``ClaudeAgentOptions``.
    options: Any = None
    error: ErrorInfo | None = None
    # C1 (T-quota-aware-backend-swap-claude-codex W3): ``None`` when C1 is off (INV-0).
    quota: QuotaTelemetry | None = None
    # T45 (loop side): the Claude Code session UUID from the SDK's
    # ``SystemMessage(subtype="init")``. Not ``session_id`` — that name belongs to
    # mindwire's per-spawn ULID on the handle (Bohr msg-4884 §2).
    cc_session_uuid: str | None = None
    # T-role-sessions-cannot-post-to-related-threads W: the session's relay tool, or ``None``
    # when relay is not attached. Lives on the session so it shares the session's lifetime.
    relay: RelayTool | None = None


class ClaudeCodeSdkSpawnError(AdapterSpawnError):
    """``spawn`` failure for the Claude Code SDK adapter (§3.4)."""


class ClaudeCodeSdkSpawnTimeoutError(ClaudeCodeSdkSpawnError, AdapterSpawnTimeoutError):
    """``connect()`` was still running when the spawn budget ran out (Bohr msg-5053 D-4).

    Before this, a proposer whose connect hung raised nothing at all: the process sat in
    ``spawn`` and the conductor's retry-then-``NEXT: human`` path (D-2 / D-3) could never start.
    Being an :class:`~spirrow_mindwire.exceptions.AdapterSpawnTimeoutError` is what lets the
    conductor retry it; error code ``adapter.spawn_timeout``, the implementer's.
    """


class ClaudeCodeSdkDeliveryError(AdapterDeliveryError):
    """``deliver_event`` failure for the Claude Code SDK adapter (§3.4)."""


class ClaudeCodeSdkHaltError(AdapterHaltError):
    """``halt`` failure for the Claude Code SDK adapter (§3.4)."""


class ClaudeCodeSdkHealthError(AdapterHealthError):
    """``health`` failure for the Claude Code SDK adapter (§3.4)."""


def _build_prompt(event: ChatroomEvent, own_role: Role) -> str:
    return build_turn_prompt(event, own_role, "Reply to this message in your role.")


class SdkTurnTimeoutError(RuntimeError):
    """The SDK turn did not finish inside the caller's time budget (v12 B-1).

    Raised by :func:`_drain_reply` when ``turn_timeout_seconds`` is exceeded
    while waiting for a ``ResultMessage``. This exists to break the observed
    hang class (T-auto-backgrounded-command-hangs-conductor-4h): the CLI can
    hold a turn open indefinitely if it moved a foreground shell command to
    a background task, and without an outer time budget the whole conductor
    is stuck behind one SDK session.

    Kept as a plain :class:`RuntimeError` subclass (not an
    :class:`AdapterError`) because the drain helper is used by multiple
    adapters — each adapter's ``deliver_event`` catches this and wraps it
    into the adapter-appropriate ``AdapterDeliveryError`` subclass with the
    ``adapter.turn_timeout`` error code.
    """


async def _drain_reply(
    client: _SdkClient,
    *,
    turn_timeout_seconds: float | None = None,
    on_init: Callable[[str], None] | None = None,
    on_rate_limit: Callable[[Any], None] | None = None,
) -> str:
    """Drain one SDK response, returning the concatenated assistant text.

    Raises :class:`~._sdk_result.SdkIsErrorSignal` when the SDK reports
    ``is_error`` on its ``ResultMessage`` — a subclass of ``RuntimeError`` that
    carries the full structured capture on ``.detail`` and emits the stdout
    marker at raise time (T-sdk-is-error-loses-the-reason).

    Raises plain ``RuntimeError`` for the other protocol violations (no
    ``ResultMessage`` at all): those did not lose reason text — the message
    itself IS the reason — so the special-purpose signal type is not warranted.

    Raises :class:`SdkTurnTimeoutError` when ``turn_timeout_seconds`` is
    passed and the whole drain does not finish inside that budget (v12
    B-1). ``None`` (the default) preserves the pre-v12 unbounded behaviour
    for adapters that have not opted in.

    The caller in :meth:`ClaudeCodeSdkAdapter.deliver_event` picks the
    ``ErrorInfo.code`` off the exception type (``adapter.sdk_is_error`` vs
    ``adapter.delivery_failed`` vs ``adapter.turn_timeout``).

    ``on_init`` (T45) is called with the Claude Code session UUID when the stream
    carries a ``SystemMessage(subtype="init")`` with a non-empty ``session_id``.
    It is called before the turn's outcome is known, so the UUID is recorded
    even for a turn that then fails — that is the turn someone will want to find
    the transcript of.

    ``on_rate_limit`` (T-quota-aware-backend-swap-claude-codex W3) is called with every
    ``RateLimitEvent`` in the stream. ``None`` (the default, and what the adapters pass when
    C1 is off) leaves the drain exactly as before.
    """
    if turn_timeout_seconds is not None:
        # PR-gate #299 round 2 blocker: ``asyncio.wait_for`` cannot tell OUR
        # deadline expiring apart from an inner ``TimeoutError`` bubbling out
        # of the SDK's own ``receive_response()`` — both surface as
        # ``TimeoutError`` in the outer catch, and wrapping unconditionally
        # would misattribute an inner network hiccup to the 30-minute turn
        # budget. Python 3.11's ``asyncio.timeout()`` returns a context
        # object whose ``.expired()`` says "MY deadline fired" vs. "no, this
        # ``TimeoutError`` came from somewhere else" — the exact distinction
        # the pre-existing comment CLAIMED but the ``wait_for`` shape could
        # never provide. Only wrap into ``SdkTurnTimeoutError`` when our
        # deadline actually expired; otherwise let the exception propagate
        # so ``deliver_event`` sees it via the ordinary
        # ``adapter.delivery_failed`` path.
        timeout_ctx = asyncio.timeout(turn_timeout_seconds)
        try:
            async with timeout_ctx:
                return await _drain_reply(
                    client,
                    turn_timeout_seconds=None,
                    on_init=on_init,
                    on_rate_limit=on_rate_limit,
                )
        except TimeoutError as exc:
            if timeout_ctx.expired():
                raise SdkTurnTimeoutError(
                    f"SDK turn did not finish inside {turn_timeout_seconds}s"
                ) from exc
            raise

    chunks: list[str] = []
    final: Any = None
    async for msg in client.receive_response():
        if isinstance(msg, AssistantMessage):
            for block in msg.content:
                if isinstance(block, TextBlock):
                    chunks.append(block.text)
        elif isinstance(msg, ResultMessage):
            final = msg
        elif isinstance(msg, RateLimitEvent):
            if on_rate_limit is not None:
                on_rate_limit(msg)
        elif on_init is not None and (uuid := _init_session_uuid(msg)) is not None:
            on_init(uuid)
    if final is None:
        # Incomplete / aborted turn — treat as a protocol error rather than a
        # silent empty reply, so deliver_event can mark the session FAILED.
        raise RuntimeError("SDK session ended without a ResultMessage")
    if getattr(final, "is_error", False):
        # Structured capture (S-1..S-4). ``capture_is_error_detail`` picks
        # ``reason_source`` from ``final``'s known fields — the pre-change
        # ``or "SDK session reported is_error"`` collapsed "result was empty"
        # into "we did not look".
        detail = capture_is_error_detail(final)
        # Raise-site marker (S-6, first of two copies). Emitting here means a
        # subsequent hard kill of the conductor still leaves the marker in the
        # log; the second copy at ``loop_runner.main`` guarantees it also
        # survives the 50-line ``session_log_tail`` window in the ordinary
        # exit path.
        emit_sdk_error_marker(detail)
        raise SdkIsErrorSignal(detail)
    return "".join(chunks)


def _init_session_uuid(msg: Any) -> str | None:
    """The Claude Code session UUID carried by an ``init`` system message, else ``None``."""
    if not isinstance(msg, SystemMessage) or msg.subtype != "init":
        return None
    value = msg.data.get("session_id") if isinstance(msg.data, dict) else None
    return value if isinstance(value, str) and value else None


async def _emit_observational(ctx: SpawnContext, event: Event) -> None:
    """Hand ``event`` to ``ctx.on_event_log`` without letting it break the caller (I7).

    The dispatcher's own sink is already isolated, but an adapter cannot assume
    it was handed that one; a raising log callback must not turn a successful
    spawn or turn into a failed one.
    """
    try:
        await ctx.on_event_log(event)
    except Exception:
        logger.warning("on_event_log raised for %s; isolated per I7", event.kind, exc_info=True)


async def _note_cc_session_uuid(session: Any, handle: SessionHandle, uuid: str | None) -> None:
    """Record ``uuid`` on ``session`` and log it, once per distinct value (T45 loop side)."""
    if uuid is None or uuid == session.cc_session_uuid:
        return
    session.cc_session_uuid = uuid
    await _emit_observational(session.ctx, cc_session_uuid_event(handle, cc_session_uuid=uuid))


async def _shutdown(client: _SdkClient) -> None:
    """Interrupt then disconnect an SDK session (bounded by ``grace`` in halt)."""
    await client.interrupt()
    await client.disconnect()


# Tool-input keys that name a path, across the read tools this adapter may be
# given. ``Grep``/``Glob`` call it ``path``; ``Read`` calls it ``file_path``.
# Those two, and nothing anticipated: a key belongs here only once a tool that
# uses it is in ``scopeable_tools``, and every other tool is refused on sight.
_PATH_INPUT_KEYS: tuple[str, ...] = ("file_path", "path")

# ``pattern`` means different things per tool, so it cannot go in the list above.
# For ``Glob`` it is a path pattern and escapes exactly like a path does —
# measured, ``../../*.env`` leaves the root while ``**/*.py`` does not. For
# ``Grep`` it is a REGEX, and treating a regex as a path would refuse ordinary
# searches for no gain.
_PATH_INPUT_KEYS_BY_TOOL: dict[str, tuple[str, ...]] = {"Glob": ("pattern",)}


@dataclass
class _PathScopeGuard:
    """``can_use_tool`` callback: a read may not leave ``root``.

    Exposing a tool is not approving it. Without this, every call the SDK sees
    is auto-approved by ``allowed_tools`` and ``Read`` takes an absolute path,
    so a role whose whole input is text written by other agents could be talked
    into quoting ``~/.aws/credentials`` back into the chatroom — which is
    replicated off this host and forwarded to an external model. The host being
    an isolated dev box bounds what a *deletion* can cost; it does not bound
    where a *credential* can travel. (Tier B, PR #157.)

    Reading outside the repository was never needed for the job this unblocks —
    checking a claim against the code the thread is about — so the scope costs
    nothing it was bought for.

    ``Path.resolve()`` on BOTH sides, then ``is_relative_to``. Never
    ``startswith``: a sibling directory that merely shares a prefix would pass,
    and a symlink out of the tree would too if only one side were resolved.
    """

    root: Path
    denials: list[str] = field(default_factory=list)

    #: The tools whose inputs this guard knows how to bound. Anything else is
    #: refused rather than waved through: a guard that silently allows what it
    #: cannot check is worse than no guard, because the caller believes there is
    #: one. ``Bash`` names its target in ``command`` and ``WebFetch`` in ``url``,
    #: neither of which this understands — so neither may run behind it.
    #: (Tier B, PR #157 round 3.)
    scopeable_tools: frozenset[str] = frozenset({"Read", "Glob", "Grep"})

    #: SDK-qualified MCP tool names admitted by exact name, with no path check: the role
    #: read-only Magickit tools (ADR-2026-12-06-26), which take no filesystem path and whose
    #: server exposes only read tools. Empty by default, so a guard built without it still admits
    #: nothing but ``scopeable_tools``. Every other name, MCP or built-in, is still refused.
    mcp_tools: frozenset[str] = frozenset()

    async def __call__(
        self,
        tool_name: str,
        tool_input: dict[str, Any],
        context: ToolPermissionContext,
    ) -> PermissionResultAllow | PermissionResultDeny:
        if tool_name in self.mcp_tools:
            return PermissionResultAllow()
        if tool_name not in self.scopeable_tools:
            return self._refuse(tool_name, tool_name, "this guard cannot bound that tool")
        root = self.root.resolve()
        keys = _PATH_INPUT_KEYS + _PATH_INPUT_KEYS_BY_TOOL.get(tool_name, ())
        for key in keys:
            if key not in tool_input:
                continue
            raw = tool_input[key]
            if not isinstance(raw, str) or not raw:
                # Present but not a path we can read. Skipping it would return
                # allow without ever checking, so the one thing this must not do
                # is `continue` (Tier B, PR #157 round 2).
                return self._refuse(tool_name, raw, f"{key} is not a usable path")
            # `~` before `is_absolute`: `Path("~/.aws/credentials")` is NOT
            # absolute, so joining it to the root makes it look contained while
            # anything that expands `~` downstream reads the real home directory.
            # Measured both ways; `a~b` is untouched, so no ordinary name is lost.
            candidate = Path(raw).expanduser()
            if not candidate.is_absolute():
                candidate = root / candidate
            try:
                resolved = candidate.resolve()
            except OSError:
                # Cannot say where it points, so do not let it be read.
                return self._refuse(tool_name, raw, "the path could not be resolved")
            if not resolved.is_relative_to(root):
                return self._refuse(tool_name, raw, f"it resolves outside {root}")
        return PermissionResultAllow()

    def _refuse(self, tool_name: str, raw: object, why: str) -> PermissionResultDeny:
        reason = (
            f"{tool_name} refused: {raw!r} — {why}. This session may read "
            f"{self.root}, and nothing else"
        )
        self.denials.append(reason)
        return PermissionResultDeny(message=reason, interrupt=True)


class ClaudeCodeSdkAdapter:
    """RoleAdapter backed by the Claude Agent SDK (ADR-06 §3.1, T11).

    ``capabilities`` deliberately **omits**
    :attr:`~spirrow_mindwire.value_objects.Capability.NAYSAYER_QUALIFIED`:
    claude-code is the same model family as ``main``, so the architecture
    must never assign it the naysayer slot (ADR-05 §5 independence
    enforcement, surfaced through ``AdapterRegistry.qualified_for`` in T13).
    """

    adapter_id: str = "claude-code-sdk"
    capabilities: frozenset[Capability] = frozenset(
        {Capability.READ_THREAD, Capability.POST_REPLY, Capability.EXECUTE_CODE}
    )

    def __init__(
        self,
        *,
        cwd: Path,
        system_prompt: str = _DEFAULT_SYSTEM_PROMPT,
        builtin_tools: Sequence[str] = (),
        can_use_tool: Any | None = None,
        allowed_tools: list[str] | None = None,
        mcp_servers: dict[str, Any] | None = None,
        model: str | None = None,
        cli_path: str | Path | None = None,
        client_factory: Callable[[Any], _SdkClient] | None = None,
        spawn_timeout_seconds: float = DEFAULT_CONNECT_TIMEOUT_SECONDS,
        readonly_mcp: McpToolCaller | None = None,
        deploy_facts: DeployFactsSources | None = None,
        obligations: ObligationsManifest | None = None,
        etiquette: QuestionEtiquette | None = None,
        relay: TurnRelayConfig | None = None,
        relay_mcp: McpToolCaller | None = None,
    ) -> None:
        self._cwd = cwd
        # T-role-sessions-cannot-post-to-related-threads W (msg-13726 Obj-1): the relay tool is
        # attached only when ``relay.enabled`` and the spawned persona is in ``relay.personas``,
        # and ``relay_mcp`` (the daemon's existing Magickit connection) is given. Default: none
        # (tests/test_relay_wiring.py::test_spawn_attaches_relay_only_when_enabled_for_persona).
        self._relay = relay
        self._relay_mcp = relay_mcp
        # T-guard-i-blocks-post-merge-readonly-checks (B'-1, human-approved Tier-C security): when
        # given, each session gets the in-process ``mindwire-deploy-facts`` server (three read-only
        # tools, fixed fields only) and its tool names in ``allowed_tools``. Only
        # ``build_proposer`` passes it; ``build_deploy_facts_mcp_server`` refuses any other role.
        self._deploy_facts = deploy_facts
        # ADR-2026-12-06-26: when a Magickit client is given, each session gets the in-process
        # ``mindwire-readonly`` server (read-only allowlist, results redacted) and its tool names
        # in ``allowed_tools``. ``None`` attaches nothing. The ``can_use_tool`` guard must admit
        # the same names; the composition root (``build_proposer``) wires both together.
        self._readonly_mcp = readonly_mcp
        # T-question-etiquette-obligations-and-jev PR-1 (Bohr msg-12840 D-2): the proposer renders
        # its loop-readable obligations, injected by the composition root (``build_proposer``) the
        # same way as the other two roles. ``None`` (or a manifest with no proposer entry) leaves
        # the prompt exactly as given.
        proposer_obligations = (
            "" if obligations is None else obligations.render_role_obligations(Role.PROPOSER)
        )
        self._system_prompt = (
            f"{system_prompt}\n\n{proposer_obligations}" if proposer_obligations else system_prompt
        )
        # The QUESTION ETIQUETTE block, read at every spawn (= every turn) from the latest revision
        # the docs clone has fetched, and appended to that session's prompt only. ``None``
        # appends nothing.
        self._etiquette = etiquette
        self._builtin_tools = list(builtin_tools)
        # The budget for ``connect()`` in ``spawn``. The implementer's number, and a constructor
        # argument only: no environment override (Bohr msg-5053 D-4).
        self._spawn_timeout_seconds = spawn_timeout_seconds
        # Both default to None = the SDK's own choice (its bundled CLI, that CLI's
        # default model), which is what every session ran on before these existed.
        # They travel together on purpose — see ``_cli_selection`` for why naming a
        # model usually forces naming a binary, and why the naysayer has neither.
        self._model = model
        self._cli_path = cli_path
        # Injected, never inferred. Exposing built-ins does not tell this class
        # WHICH bound applies — a filesystem scope is right for a role that only
        # reads the tree, and wrong for anything reaching an MCP tool whose
        # ``path`` is a URI or a JSON pointer. The composition root knows; this
        # does not. (Tier B, PR #157 round 3.)
        self._can_use_tool = can_use_tool
        self._allowed_tools = allowed_tools or []
        self._mcp_servers = mcp_servers or {}
        self._client_factory = client_factory or _default_client_factory
        self._sessions: dict[SessionHandle, _Session] = {}

    async def spawn(
        self,
        thread_ref: ThreadRef,
        role: Role,
        ctx: SpawnContext,
    ) -> SessionHandle:
        telemetry = TurnTelemetryState()
        mcp_servers = dict(self._mcp_servers)
        allowed_tools = list(self._allowed_tools)
        etiquette_block = (
            "" if self._etiquette is None else await asyncio.to_thread(self._etiquette.render)
        )
        if self._readonly_mcp is not None:
            # Built per session: its read events go to this session's ``on_event_log``.
            mcp_servers[READONLY_SERVER_NAME] = build_readonly_mcp_server(
                self._readonly_mcp, role=role, on_event=ctx.on_event_log
            )
            allowed_tools.extend(READONLY_ALLOWED_TOOLS)
        if self._deploy_facts is not None:
            mcp_servers[DEPLOY_FACTS_SERVER_NAME] = build_deploy_facts_mcp_server(
                self._deploy_facts, role=role, on_event=ctx.on_event_log
            )
            allowed_tools.extend(DEPLOY_FACTS_ALLOWED_TOOLS)
        relay_binding = None
        if self._relay is not None and self._relay_mcp is not None:
            relay_binding = build_relay_binding(
                enabled=self._relay.enabled,
                personas=self._relay.personas,
                turn=RelayTurn(
                    thread_ref.project_id, thread_ref.thread_id, "", ctx.own_instance_id
                ),
                post=mcp_relay_post(self._relay_mcp),
            )
        if relay_binding is not None:
            mcp_servers[RELAY_SERVER_NAME] = relay_binding[0]
            allowed_tools.extend(RELAY_ALLOWED_TOOLS)
        options = ClaudeAgentOptions(
            cwd=self._cwd,
            # Through a file, as the other two roles do (see ``_command_line``).
            system_prompt=system_prompt_file(join_prompt(self._system_prompt, etiquette_block)),
            # ``tools=[]`` DISABLES every built-in (SDK 0.1.77 -> ``--tools ""``).
            # It is not "expose only what allowed_tools names" — that reading is
            # what left the implementer with no hands until T37 #1, and it is why
            # a proposer constructed with the default here can read nothing at
            # all. The composition root decides what a role may see; the default
            # stays empty so text-only remains text-only unless asked otherwise.
            tools=self._builtin_tools,
            allowed_tools=allowed_tools,
            mcp_servers=mcp_servers,
            # Exposure is not approval: `allowed_tools` auto-approves, so any
            # bound has to be a guard. Which bound is the caller's call.
            can_use_tool=self._can_use_tool,
            # Host settings / MCP config stay out; see ``_session_isolation`` for
            # what that prevents and what it cost to learn.
            **session_isolation_kwargs(),
            # I-4 (T-gate-records-submitted-review-id msg-9923): this session holds
            # built-in tools and so a shell; it gets none of the daemon's tokens.
            env=scrubbed_secret_env(),
            # Model / CLI binary, omitted entirely when the composition root chose
            # neither (see ``_cli_selection``).
            **cli_selection_kwargs(model=self._model, cli_path=self._cli_path),
            # D-1' Point-4: observe auto-compaction of this reused session (primary path only).
            hooks=precompact_hooks(telemetry),
        )
        connect_started = time.monotonic()
        client: _SdkClient | None = None
        try:
            check_command_line(options)
            client = self._client_factory(options)
            await connect_bounded(client, self._spawn_timeout_seconds)
        except SdkConnectTimeoutError as exc:
            # By the time this is reached the SDK (0.1.77) has already ended the CLI process it
            # started: its ``connect()`` does that itself when cancelled (see ``_connect_budget``).
            # The disconnect below is kept as a bounded second attempt, as the implementer has,
            # for an SDK that stops doing so. What nothing here reaches is whatever that CLI
            # process started itself: unlike the implementer there is no Job Object behind this
            # adapter, so those descendants are not reaped by a timeout (PR-gate #385 advisory).
            if client is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(client.disconnect(), timeout=5.0)
            raise ClaudeCodeSdkSpawnTimeoutError(
                f"adapter.spawn_timeout: SDK spawn did not connect inside "
                f"{self._spawn_timeout_seconds}s for role {role.value} on "
                f"thread {thread_ref.thread_id}",
                adapter_id=self.adapter_id,
                timeout_s=self._spawn_timeout_seconds,
            ) from exc
        except Exception as exc:
            raise ClaudeCodeSdkSpawnError(
                f"spawn failed for role {role.value} on thread {thread_ref.thread_id}: {exc}"
            ) from exc

        now = datetime.now(UTC)
        handle = SessionHandle(
            session_id=new_ulid(),
            instance_id=ctx.own_instance_id,
            adapter_id=self.adapter_id,
            thread_ref=thread_ref,
            role=role,
            started_at=now,
        )
        self._sessions[handle] = _Session(
            client=client,
            ctx=ctx,
            own_role=role,  # == ctx.own_role by dispatcher contract (Gap-2 (b))
            state=SessionState.IDLE,
            last_active_at=now,
            # Store the same ``ClaudeAgentOptions`` object handed to the SDK
            # so the harness can derive the source marker from it on every
            # reply without asking the agent to declare it (D3 / msg-805).
            options=options,
            telemetry=telemetry,
            quota=quota_telemetry_from_env(cli_path=self._cli_path),
            relay=None if relay_binding is None else relay_binding[1],
        )
        # T43: connect() has returned, so this handle is usable now.
        await _emit_observational(
            ctx, spawn_ready_event(handle, after_s=time.monotonic() - connect_started)
        )
        return handle

    def source_marker_options(self, handle: SessionHandle) -> Any:
        """Return the ``ClaudeAgentOptions`` for ``handle``, or ``None`` if unknown.

        Public so the dispatcher can retrieve the exact options object the
        SDK client was spawned with (msg-834 §2 (a)) and hand it to
        :func:`spirrow_mindwire.source_marker.render_source_marker`. This
        getter is the seam that lets **this** file — the adapter — never
        import the marker builder (msg-834 §2 (c)): the adapter exposes the
        options, and the dispatcher (which does import the builder) reads
        them through the port.
        """
        session = self._sessions.get(handle)
        return None if session is None else session.options

    async def deliver_event(self, handle: SessionHandle, event: ChatroomEvent) -> None:
        session = self._sessions.get(handle)
        if session is None:
            raise ClaudeCodeSdkDeliveryError(f"unknown session {handle.session_id}")
        if session.state in _SHUTDOWN_STATES:
            # No delivery to a halting or terminal session (avoids a query()
            # racing halt()'s interrupt/disconnect; I8 shutdown is one-way).
            raise ClaudeCodeSdkDeliveryError(
                f"session {handle.session_id} is {session.state.value}; cannot deliver"
            )
        if event.event_type is not EventType.NEW_MESSAGE:
            # Phase 1 handles NEW_MESSAGE only; other event types are no-ops here.
            #
            # Logged, not silent (design §6.1): a drop that leaves no trace is how the
            # self-handoff stall stayed invisible for days — the round ended on NO_PROGRESS and
            # nothing anywhere said WHY nothing was delivered. The delivery is still dropped;
            # only the silence is removed.
            logger.warning(
                "deliver_event dropped: session=%s event=%s is not NEW_MESSAGE (no-op in Phase 1)",
                handle.session_id,
                event.event_type.value,
            )
            return
        payload = event.payload
        if payload.author == handle.instance_id:
            # instance self-filter (Gap-2 (b), I3 v2.2): drop our own post echoed
            # back — replies are now posted with author = instance_id (e.g.
            # "proposer-1"), so the filter compares against our instance_id, not
            # the bare role. Defends against a dispatcher routing bug causing a
            # self-reply loop.
            #
            # This is the return that hid the self-handoff stall (design §6.1). The conductor
            # now refuses to spawn a self-handoff at all, so reaching here means something
            # routed one anyway — which is exactly when a human needs to be able to find out.
            # The filter stays (it is the last line of defence against a self-reply loop); the
            # silence does not.
            logger.warning(
                "deliver_event dropped: session=%s event=%s author=%s is this instance itself "
                "(self-filter). Nothing was delivered and no reply will be posted.",
                handle.session_id,
                event.event_id,
                payload.author,
            )
            return

        if session.relay is not None:
            # The delivered message is this turn's head; a new turn gets a fresh guard. The
            # ``finally`` below ends the turn on every exit of processing, so the tool is live only
            # while this delivery is being processed
            # (tests/test_relay_wiring.py::test_relay_is_live_only_while_a_delivery_is_processing).
            session.relay.begin_turn(payload.msg_id)
        session.state = SessionState.PROCESSING
        # Two separate try/excepts (T-sdk-is-error-loses-the-reason D-3(c)):
        # ``adapter.sdk_is_error`` (SDK returned an is_error ResultMessage),
        # ``adapter.on_reply_failed`` (the dispatcher's on_reply callback raised)
        # and ``adapter.delivery_failed`` (the general catch-all — query() blew
        # up, receive_response() disconnected, etc.) each need a different
        # ``next hand``, and the pre-change single-code catch collapsed all
        # three onto the general code. The three-way split lives here rather
        # than in a shared helper because the wrapping ``ClaudeCodeSdkDeliveryError``
        # is class-specific and the ``on_reply`` seam is only present in the
        # adapter, not the drain.
        observed_uuid: list[str] = []
        try:
            prompt = _build_prompt(event, session.own_role)
            log_prompt(event, prompt, session.telemetry)
            await session.client.query(prompt)
            body = await _drain_reply(
                session.client,
                on_init=observed_uuid.append,
                on_rate_limit=None if session.quota is None else session.quota.on_rate_limit,
            )
            await log_context_usage(session.client, session.telemetry)
        except SdkIsErrorSignal as sig:
            session.state = SessionState.FAILED
            session.error = ErrorInfo(
                code="adapter.sdk_is_error",
                message=str(sig),
                raised_at=datetime.now(UTC),
            )
            raise ClaudeCodeSdkDeliveryError(
                f"deliver_event failed for session {handle.session_id}: {sig}"
            ) from sig
        except Exception as exc:
            session.state = SessionState.FAILED
            session.error = ErrorInfo(
                code="adapter.delivery_failed",
                message=str(exc),
                raised_at=datetime.now(UTC),
            )
            raise ClaudeCodeSdkDeliveryError(
                f"deliver_event failed for session {handle.session_id}: {exc}"
            ) from exc
        finally:
            # T45: recorded on success AND failure — a failed turn is the one whose
            # transcript someone will go looking for.
            if session.relay is not None:
                session.relay.end_turn()
            await _note_cc_session_uuid(session, handle, next(iter(observed_uuid), None))
            if session.quota is not None:
                await session.quota.flush_after_turn()

        # on_reply outside the SDK-drain try but still inside a try — the
        # pre-change comment ("on_reply is inside the try: a raising dispatcher
        # callback must not leave the session stuck in PROCESSING") is still
        # load-bearing; the split only teaches it a different error code.
        try:
            await session.ctx.on_reply(
                ReplyDraft(
                    body=body,
                    reply_to_msg_id=payload.msg_id,
                    adapter_metadata={"adapter_id": self.adapter_id},
                )
            )
        except Exception as exc:
            session.state = SessionState.FAILED
            session.error = ErrorInfo(
                code="adapter.on_reply_failed",
                message=str(exc),
                raised_at=datetime.now(UTC),
            )
            raise ClaudeCodeSdkDeliveryError(
                f"deliver_event failed for session {handle.session_id}: {exc}"
            ) from exc

        session.last_active_at = datetime.now(UTC)
        session.state = SessionState.IDLE

    async def halt(
        self,
        handle: SessionHandle,
        *,
        grace: timedelta = timedelta(seconds=5),
    ) -> None:
        session = self._sessions.get(handle)
        if session is None or session.state in _SHUTDOWN_STATES:
            # Idempotent no-op on unknown / halting / terminal (I8).
            return
        session.state = SessionState.HALTING
        try:
            # ``grace`` bounds the interrupt+disconnect shutdown; a hang past
            # the budget (asyncio.TimeoutError) fails the halt rather than
            # blocking indefinitely.
            await asyncio.wait_for(_shutdown(session.client), timeout=grace.total_seconds())
        except Exception as exc:
            session.state = SessionState.FAILED
            session.error = ErrorInfo(
                code="adapter.halt_failed",
                message=str(exc),
                raised_at=datetime.now(UTC),
            )
            raise ClaudeCodeSdkHaltError(
                f"halt failed for session {handle.session_id}: {exc}"
            ) from exc
        session.state = SessionState.HALTED

    async def health(self, handle: SessionHandle) -> HealthStatus:
        session = self._sessions.get(handle)
        if session is None:
            raise ClaudeCodeSdkHealthError(f"unknown session {handle.session_id}")
        return HealthStatus(
            state=session.state,
            last_active_at=session.last_active_at,
            error=session.error,
            # observability only (I2): no exception code here — that lives in error.code.
            details={"adapter_id": self.adapter_id, "session_id": handle.session_id},
        )


__all__ = [
    "ClaudeCodeSdkAdapter",
    "ClaudeCodeSdkDeliveryError",
    "ClaudeCodeSdkHaltError",
    "ClaudeCodeSdkHealthError",
    "ClaudeCodeSdkSpawnError",
    "SdkTurnTimeoutError",
]
