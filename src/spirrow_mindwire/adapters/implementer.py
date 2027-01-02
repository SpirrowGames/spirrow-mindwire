"""Stage 3 — ``ImplementerSdkAdapter`` (ADR-2026-05-23-07 §2.3, T19).

The third role of the loop: an ``EXECUTE_CODE`` adapter that runs the
implementer on a Claude Agent SDK session. Unlike
:class:`~spirrow_mindwire.adapters.claude_code_sdk.ClaudeCodeSdkAdapter` (the
proposer, which is given Read/Glob/Grep and nothing else), this adapter lets the
SDK session use code / git / fs tools without a per-call gate.

There used to be one: an operation classifier plus a ``can_use_tool`` allow-list
that denied four Tier C operations and branch-scoped the destructive git verbs.
It was removed on 2026-08-20 after its reach was measured against what it cost.
What it still guarded, end to end, was a single operation — ``gh release``. The
package-manager publishes it also named cannot run here at all (`npm`, `twine`,
`docker` and `gem` are not installed and no credentials for them exist), ``gh
repo delete`` needs a ``delete_repo`` scope the loop's token does not carry, and
a merge to ``main`` is refused by the GitHub org ruleset, which the loop's
identity cannot bypass. Against that, the gate halted five sessions in one day —
three of them for writing the word "release" inside a quoted argument — because
a denial is fail-loud by design. A regex over a raw command string cannot tell a
quoted mention from a command, and ``exec.code`` was unconditional anyway, so
nothing it enforced survived contact with intent.

What holds the invariants now sits outside the agent, where it can be enforced
rather than predicted:

* the GitHub org ruleset ``guard-default-branch`` — ``main`` cannot be pushed,
  force-pushed, deleted, or merged without a human approval, on every repository
  in the org, with no bypass for the loop's identity;
* :mod:`spirrow_mindwire.preflight` — P0/P1/P2 at the composition root, which
  refuse to start the loop at all unless the repository it is about to work in
  is separate from the daemon's own checkout, has remotes under the org, and has
  that server-side protection actually in place;
* the egress proxy's allow-list, for anything trying to leave the host;
* the implementer's own clone being disposable.

What that leaves unguarded, deliberately: pushing a named tag, and deleting a
remote branch other than the default one. The removed allow-list did block both
(a tag name is outside the branch glob, so ``git push origin v1.0.0`` was denied
— though ``git push origin --tags`` was not, so the bar was already porous). A
tag ruleset would cover it properly, and it is not being added.

The decision rule behind that, which is the thing to argue with if this ever
looks wrong: ``main`` is the only ref whose loss is not recoverable, and it is
protected server-side by something the loop cannot bypass. A deleted branch can
be pushed back from its SHA, a stray tag can be deleted, a wrecked clone can be
thrown away. So the question for each further guard is not "could this go
wrong" but "would it be unrecoverable if it did", and for everything except
``main`` the answer is no. Building and maintaining guards for the recoverable
cases has a real cost — this one cost five halted sessions in a day and three
review rounds — and that cost is paid out of the time the project exists to
spend elsewhere.

Inference routing (ADR-07 §2.4 / env spec §3-§4): the implementer PC holds no
Anthropic key — inference goes **via Lexora** (which routes to cloud Claude).
This adapter therefore **never** lets the SDK reach ``api.anthropic.com``
directly: it requires an explicit ``inference_base_url`` (or
``MINDWIRE_IMPLEMENTER_BASE_URL``), wired into the SDK as ``ANTHROPIC_BASE_URL``,
and **refuses to spawn** if none is configured (no silent fallback to the
default endpoint).
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import sys
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, NoReturn

from claude_agent_sdk import (
    ClaudeAgentOptions,
)

from ..claude_code.tools.ledger_server import (
    LEDGER_ALLOWED_TOOLS,
    LEDGER_SERVER_NAME,
    build_ledger_mcp_server,
)
from ..claude_code.tools.readonly_server import (
    READONLY_ALLOWED_TOOLS,
    READONLY_SERVER_NAME,
    build_readonly_mcp_server,
)
from ..conductor.handoff import (
    StopLine,
    build_handoff_protocol_block,
    parse_next_token,
    terminal_form_roster_free,
)
from ..conductor.run_budget import RUN_KILL_UNCONFIRMED_EXIT_CODE
from ..dispatcher.event_log import spawn_ready_event
from ..exceptions import (
    AdapterDeliveryError,
    AdapterHaltError,
    AdapterHealthError,
    AdapterSpawnError,
    AdapterSpawnTimeoutError,
)
from ..gh_write_guard import P1_PROMPT_BLOCK, gh_write_guard_hooks
from ..magickit.client import McpToolCaller
from ..magickit.ledger_notes import (
    PROCESS_TASK_LOCKS,
    LedgerHead,
    LedgerJournal,
    LedgerNotes,
    TaskLocks,
)
from ..naysayer.adr_index import load_adr_entries
from ..obligations import ObligationsManifest
from ..ports import SpawnContext
from ..question_etiquette import PromptBlock, join_prompt
from ..thread_context import build_turn_prompt
from ..turn_isolation.errors import TURN_LAUNCH_ROUTE_FAILED, TurnIsolationStop
from ..ulid_util import new_ulid
from ..value_objects import (
    Capability,
    ChatroomEvent,
    ErrorInfo,
    EventType,
    HealthStatus,
    ReplyDraft,
    Role,
    SessionHandle,
    SessionState,
    ThreadRef,
)
from . import _sdk_job_hook
from ._cli_selection import cli_selection_kwargs
from ._command_line import check_command_line, system_prompt_file
from ._connect_budget import DEFAULT_CONNECT_TIMEOUT_SECONDS
from ._env_scrub import scrubbed_secret_env
from ._quota_telemetry import QuotaTelemetry, quota_telemetry_from_env
from ._sdk_job_hook import (
    _JOB_HANDLE_CTX,
    JobState,
)
from ._session_isolation import session_isolation_kwargs
from ._stall_observer import StallObserver, job_activity_fields, spawn_env_has_api_key
from ._turn_telemetry import (
    TurnTelemetryState,
    log_context_usage,
    log_prompt,
    precompact_hooks,
)

# Reuse the SDK session glue (same package, identical reply-drain protocol).
from .claude_code_sdk import (
    SdkTurnTimeoutError,
    _default_client_factory,
    _drain_reply,
    _emit_observational,
    _note_cc_session_uuid,
    _SdkClient,
    _shutdown,
)

# Default budgets for the two v12 timeouts (T-auto-backgrounded-command-hangs-\
# conductor-4h). Both are conservative — smaller than the Task Scheduler's 4 h
# wall by a wide margin, larger than any healthy turn. Overridable via the
# constructor + env vars for operational tuning.
# The spawn budget is the shared connect budget: the proposer uses the same number (Bohr msg-5053
# D-4), and defining this one from it is what keeps the two from drifting.
_DEFAULT_SPAWN_TIMEOUT_SECONDS = DEFAULT_CONNECT_TIMEOUT_SECONDS
#: 63 minutes (T-implementer-long-job-outlives-turn-budget PR-2, ruling msg-15786 A, Bohr
#: msg-15834 §1.1): a full gate plus a fix fits one turn. A turn gone silent with no tool pending
#: is ended earlier by the silence stop (``StallObserver.silence_s``, 600 s, checked every
#: :data:`_STALL_POLL_S`); a turn waiting on a pending tool, or on the query before the drain
#: starts, is still bounded by this ceiling only. The conductor's reserve is
#: this + ``YIELD_MARGIN_S`` and must fit the soft run budget, pinned by
#: tests/test_implementer_stall_observer.py::test_default_turn_reserve_fits_soft_run_budget.
_DEFAULT_TURN_TIMEOUT_SECONDS = 3780.0

#: How often the turn watchdog asks the stall observer whether the silence stop is due (PR-2).
#: A wedged turn sends no next message, so judging on arrival alone could never fire.
_STALL_POLL_S = 5.0


#: T-implementer-long-job-outlives-turn-budget v6 §2 — how long the turn drain may take to
#: honour its cancel once the turn budget has fired. Past it the drain is "unconfirmed" and the
#: process leaves through :func:`_exit_shutdown_unconfirmed` instead of the asyncio runner.
_DRAIN_CANCEL_CONFIRM_S = 10.0

#: v6 §2 — how long ``halt`` waits for the Job's ``ActiveProcesses`` to read 0 after terminating it.
_JOB_EXIT_CONFIRM_S = 15.0

#: The error code on the stop line of the shutdown-unconfirmed exit.
SHUTDOWN_UNCONFIRMED_CODE = "adapter.shutdown_unconfirmed"

#: Called with ``(what, job_state)`` when a shutdown step cannot be confirmed; never returns.
ShutdownUnconfirmedHook = Callable[[str, "JobState | None"], NoReturn]


def _exit_shutdown_unconfirmed(what: str, job_state: JobState | None) -> NoReturn:
    """Leave the process with exit 7 without running the asyncio runner's teardown (v6 §2).

    Reached only when a shutdown step could not be confirmed (``what`` names it: ``drain`` or
    ``job``).
    The runner's teardown would cancel and then await every task still alive — including the
    one that just ignored its cancel — so it could wait forever; ``os._exit`` skips the runner,
    ``finally`` blocks and ``atexit``. Order: terminate the Job once whatever the result, then
    flush one stop line, then exit with :data:`RUN_KILL_UNCONFIRMED_EXIT_CODE`, on which the
    sweep wrapper skips slot-finish and keeps the lease. Pinned by
    tests/test_implementer_shutdown_unconfirmed.py::test_drain_ignoring_cancel_exits_7_under_real_runner.
    """
    if job_state is not None:
        with contextlib.suppress(Exception):
            _sdk_job_hook.terminate_and_confirm_exit(job_state)
    with contextlib.suppress(Exception):
        # The stall summary was logged at the cutoff; make sure it reaches the sink first.
        for h in logging.getLogger().handlers + logger.handlers:
            h.flush()
    with contextlib.suppress(Exception):
        sys.stdout.write(
            f"conductor stopped: reason=adapter_error error_code={SHUTDOWN_UNCONFIRMED_CODE} "
            f"unconfirmed={what}\n"
        )
        sys.stdout.flush()
    os._exit(RUN_KILL_UNCONFIRMED_EXIT_CODE)


async def _confirm_cancelled(
    task: asyncio.Future[Any], on_unconfirmed: Callable[[], NoReturn]
) -> None:
    """Cancel ``task`` and wait at most :data:`_DRAIN_CANCEL_CONFIRM_S` for it to end.

    The wait is shielded: a further cancel of the caller does not cut the confirmation short
    (Obj-1-1 of PR #713). When ``task`` has not ended inside the window, ``on_unconfirmed`` is
    called (it does not return) — it takes priority over a caller cancel. A caller cancel that
    arrived during the wait is remembered and re-raised once the confirmation succeeded
    (PR #713 Obj-2-1). Pinned by
    tests/test_implementer_shutdown_unconfirmed.py::test_external_cancel_of_stubborn_drain_calls_unconfirmed
    and ::test_cancel_during_timeout_confirmation_propagates.
    """
    task.cancel()
    waiter = asyncio.ensure_future(asyncio.wait({task}, timeout=_DRAIN_CANCEL_CONFIRM_S))
    caller_cancelled = False
    while not waiter.done():
        try:
            await asyncio.shield(waiter)
        except asyncio.CancelledError:
            caller_cancelled = True
    if not task.done():
        on_unconfirmed()
    if not task.cancelled():
        with contextlib.suppress(BaseException):
            task.exception()
    if caller_cancelled:
        raise asyncio.CancelledError


def _call_expired(on_expired: Callable[[], None]) -> None:
    """Run the cutoff callback; an ``Exception`` from it is logged, never propagated.

    The callback is observation (PR #713 Obj-2-3): its failure must not keep the task from
    being cancelled and confirmed. Pinned by
    tests/test_implementer_shutdown_unconfirmed.py::test_raising_on_expired_still_cancels_and_confirms.
    """
    try:
        on_expired()
    except Exception:
        with contextlib.suppress(Exception):
            logger.warning("implementer.on_expired failed; cancelling anyway", exc_info=True)


class SdkTurnStalledError(SdkTurnTimeoutError):
    """The turn was stopped by the PR-2 silence watchdog, not by the ceiling.

    A subclass of :class:`SdkTurnTimeoutError` so everything after the stop is the timeout's
    handling (same cancel, same exit 7 when unconfirmed, same ``adapter.turn_timeout`` code);
    only the ``implementer.stall_stop`` log line tells the two apart. That line is written when
    the stop is decided, before the cancel is confirmed, so an exit 7 carries it too. Pinned by
    tests/test_implementer_stall_observer.py::test_stall_stop_is_handled_as_turn_timeout and
    ::test_stall_stop_unconfirmed_cancel_takes_exit_path.
    """

    def __init__(self, message: str, *, silence_s: float) -> None:
        super().__init__(message)
        self.silence_s = silence_s


class _NotStartedBeforeDeadlineError(Exception):
    """Raised inside :func:`_run_bounded`'s task when its first run comes after the deadline."""


class _FinishedAfterDeadline:
    """Returned (not raised) by :func:`_run_bounded`'s task when its work returned at or after the
    deadline. A return, so a task orphaned by an unconfirmed cancel that later finishes leaves no
    never-retrieved exception behind."""


async def _run_bounded(
    make: Callable[[], Awaitable[Any]],
    *,
    deadline: float,
    on_unconfirmed: Callable[[], NoReturn],
    on_expired: Callable[[], None] = lambda: None,
    what: str = "SDK turn",
    stall_due: Callable[[], float | None] | None = None,
    poll_s: float | None = None,
    on_stall: Callable[[float], None] = lambda _silence_s: None,
) -> Any:
    """Run ``make()`` as its own task, bounded by the absolute ``deadline`` (v6 §2, v12 B-1).

    ``deadline`` is a ``time.monotonic()`` value, taken unchanged from the caller (the turn's one
    deadline): the helper never rebuilds it from a relative allowance, so a delay before the call
    cannot extend it (PR #713 Obj-4-1, pinned by tests/test_implementer_shutdown_unconfirmed.py::
    test_clock_past_deadline_before_call_never_starts_work).
    Returns the task's result, or re-raises what it raised. A deadline already passed never
    calls ``make``, and neither does a task whose first run comes after the deadline: no SDK
    work starts after the deadline (PR #713 Obj-2-2 / Obj-3-1, pinned by
    tests/test_implementer_shutdown_unconfirmed.py::test_exhausted_allowance_never_starts_work
    and ::test_delayed_first_run_past_deadline_never_starts_work).
    A result is accepted only if the work returned before the deadline, judged by the clock read
    inside the task right after the work returned — not by when the caller resumes — so work that
    held the loop past the deadline is a timeout, and an in-time result is kept even if the
    caller resumes late (PR #713 Obj-5-1, pinned by
    tests/test_implementer_shutdown_unconfirmed.py::test_work_finishing_after_deadline_is_a_timeout
    and ::test_in_time_result_kept_when_caller_resumes_late).
    When the budget fires, ``on_expired`` runs first (it freezes the stall observation at the
    cutoff; its failure is isolated by :func:`_call_expired`), then the task is cancelled and
    confirmed via :func:`_confirm_cancelled`; a confirmed cancel raises
    :class:`SdkTurnTimeoutError`. A cancel of the caller also goes through the same
    confirmation before it propagates. Pinned by tests/test_implementer_shutdown_unconfirmed.py.
    With ``stall_due`` (PR-2), the wait wakes every ``poll_s`` and asks it for a due silence;
    a due silence runs the same ``on_expired`` + cancel + confirm and raises
    :class:`SdkTurnStalledError`. ``on_stall`` runs once with the silence as soon as the stop is
    decided, before ``on_expired`` and the cancel, so its diagnostic survives an unconfirmed
    cancel; its failure is isolated. On every wake the task's own completion is checked first,
    then the deadline, then ``stall_due``: a turn that finished is never also stopped, and at the
    deadline the stop is the ordinary timeout. Pinned by
    tests/test_implementer_stall_observer.py::test_watchdog_stops_silent_turn,
    ::test_watchdog_prefers_finished_task and ::test_watchdog_ceiling_wins_over_stall_at_deadline.
    """
    if time.monotonic() >= deadline:
        _call_expired(on_expired)
        raise SdkTurnTimeoutError(f"{what} not started: the turn deadline has passed")

    async def _start_if_in_time() -> Any:
        # The task's first run can come after the deadline (the loop was busy with other
        # callbacks): check the absolute deadline here, right before ``make`` (PR #713 Obj-3-1,
        # pinned by tests/test_implementer_shutdown_unconfirmed.py::
        # test_delayed_first_run_past_deadline_never_starts_work).
        if time.monotonic() >= deadline:
            raise _NotStartedBeforeDeadlineError
        result = await make()
        # Completion is judged here, inside the task (PR #713 Obj-5-1): work that returns
        # without yielding can finish after the deadline before the loop services the timeout.
        if time.monotonic() >= deadline:
            return _FinishedAfterDeadline()
        return result

    task = asyncio.ensure_future(_start_if_in_time())
    poll = _STALL_POLL_S if poll_s is None else poll_s
    stalled: float | None = None
    try:
        while True:
            remaining = max(deadline - time.monotonic(), 0.0)
            wait_s = remaining if stall_due is None else min(remaining, poll)
            done, _ = await asyncio.wait({task}, timeout=wait_s)
            if task in done or time.monotonic() >= deadline:
                break
            if stall_due is not None:
                stalled = stall_due()
                if stalled is not None:
                    break
    except BaseException:
        try:
            _call_expired(on_expired)
        finally:
            await _confirm_cancelled(task, on_unconfirmed)
        raise
    if stalled is not None:
        with contextlib.suppress(Exception):
            on_stall(stalled)
        try:
            _call_expired(on_expired)
        finally:
            await _confirm_cancelled(task, on_unconfirmed)
        raise SdkTurnStalledError(
            f"{what} stopped after {stalled:.1f} s of silence with no tool pending",
            silence_s=stalled,
        )
    if task in done:
        if not task.cancelled():
            exc = task.exception()
            if isinstance(exc, _NotStartedBeforeDeadlineError):
                _call_expired(on_expired)
                raise SdkTurnTimeoutError(f"{what} not started: the turn deadline has passed")
            if exc is None and isinstance(task.result(), _FinishedAfterDeadline):
                _call_expired(on_expired)
                raise SdkTurnTimeoutError(f"{what} finished after the turn deadline")
        return task.result()
    try:
        _call_expired(on_expired)
    finally:
        await _confirm_cancelled(task, on_unconfirmed)
    raise SdkTurnTimeoutError(f"{what} did not finish before the turn deadline")


async def _drain_reply_bounded(
    client: _SdkClient,
    *,
    deadline: float,
    on_init: Callable[[str], None],
    on_unconfirmed: Callable[[], NoReturn],
    on_expired: Callable[[], None] = lambda: None,
    on_rate_limit: Callable[[Any], None] | None = None,
    stall_due: Callable[[], float | None] | None = None,
    on_stall: Callable[[float], None] = lambda _silence_s: None,
) -> str:
    """The turn drain under :func:`_run_bounded`, bounded by the absolute ``deadline``.

    ``stall_due`` / ``on_stall`` are the PR-2 silence watchdog's check and its stop hook (see
    :func:`_run_bounded`).

    ``on_rate_limit`` is passed through to :func:`_drain_reply` (C1, T-quota-aware-backend-swap-
    claude-codex W3); ``None`` leaves the drain as before."""
    result: str = await _run_bounded(
        lambda: _drain_reply(client, on_init=on_init, on_rate_limit=on_rate_limit),
        deadline=deadline,
        on_unconfirmed=on_unconfirmed,
        on_expired=on_expired,
        stall_due=stall_due,
        on_stall=on_stall,
    )
    return result


logger = logging.getLogger(__name__)


class _ObservedClient:
    """The session client as the turn drain sees it: every streamed message also goes to the
    stall watch (observation only — the message itself is passed on unchanged)."""

    def __init__(self, inner: _SdkClient, observer: StallObserver) -> None:
        self._inner = inner
        self._observer = observer

    async def receive_response(self) -> Any:
        async for msg in self._inner.receive_response():
            self._observer.observe(msg)
            yield msg

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)


def turn_deadline_block(deadline: datetime) -> str:
    """D3 (v3 §3 / v6): the turn's ceiling as an absolute UTC time, and the rules that follow."""
    stamp = deadline.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
    return (
        f"TURN DEADLINE: this turn is cut off at {stamp} (UTC); nothing unpushed survives the "
        "cut. Check the clock (`date -u`) before anything long.\n"
        "- Before a long gate or build, commit and push what you have to your feature branch, "
        "so a cut-off turn still leaves it on the remote.\n"
        "- Do not start a step that cannot finish before the deadline; stop at a clean point and "
        "use CONTINUE instead.\n"
        "- Do not end the turn relying on a background job's result: nothing reads it after the "
        "turn ends. Wait for it in the turn, or do not start it.\n"
        "- A job that needs hours does not fit one turn: hand it back to the proposer to re-cut "
        "the scope instead of starting it."
    )


def has_control_line(body: str) -> bool:
    """Does ``body`` end in a control line the conductor reads (a ``NEXT:`` or ``STOP: done``)?"""
    if parse_next_token(body) is not None:
        return True
    return isinstance(terminal_form_roster_free(body), StopLine)


#: The one line a D4 repair answer may be (PR #713 Obj-2-4, fix_cut): a bare ``NEXT:`` to a
#: participant or a PR-gate ref, or ``STOP: done``. Forms that need companion lines (``NEXT:
#: human``, ``BLOCKED-ON:``, ``CONTINUE:``) are not accepted until companion validation exists.
_REPAIR_LINE_RE = re.compile(
    r"^(?:NEXT: (?:pr-review [A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+#[0-9]+|[A-Za-z][A-Za-z0-9_-]*)"
    r"|STOP: done)$"
)

#: Reserved words a lone repaired ``NEXT:`` may not name: each needs companion lines or is retired.
_REPAIR_REFUSED_NAMES = frozenset({"human", "none", "operator"})


def is_control_line_only(addition: str) -> bool:
    """Is ``addition`` exactly one routable control line, and nothing else?

    The D4 acceptance check (PR #713 Obj-1-6, Obj-2-4): after stripping surrounding whitespace,
    the addition is a single line matching :data:`_REPAIR_LINE_RE` — ``NEXT: <participant>``,
    ``NEXT: pr-review <owner/repo#n>`` or ``STOP: done`` — that :func:`has_control_line` reads.
    Pinned by tests/test_implementer_stall_observer.py::test_is_control_line_only.
    """
    text = addition.strip()
    if "\n" in text or "\r" in text or not _REPAIR_LINE_RE.match(text):
        return False
    if text.startswith("NEXT: ") and text[len("NEXT: ") :].lower() in _REPAIR_REFUSED_NAMES:
        return False
    return has_control_line(text)


#: D4's dedicated prompt (v2): asks only for the missing control line, not a new reply.
CONTROL_LINE_REPAIR_PROMPT = (
    "Your reply above did not end with a control line, so the conductor cannot route it. "
    "Reply with ONLY the one control line it should have ended with: `NEXT: <participant name>` "
    "or `STOP: done`. Nothing else: no other line, no repeat or change of the reply, and do not "
    "run any tool."
)


def _read_float_env(name: str, default: float) -> float:
    """Read a float from ``os.environ``; return ``default`` if unset or malformed.

    A malformed value is logged (would be, if we had a logger here — the
    dispatcher's log capture picks up the ``ValueError`` message) and then
    ignored: the whole point of an env override is to be safe under
    operator error, not to break the daemon at import.
    """
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    try:
        return float(raw)
    except ValueError:
        return default


def implementer_turn_timeout_s() -> float:
    """The implementer's turn timeout as the adapter resolves it when none is passed in.

    ``MINDWIRE_IMPLEMENTER_TURN_TIMEOUT_SECONDS`` or :data:`_DEFAULT_TURN_TIMEOUT_SECONDS`. The
    conductor's run budget reads it to size the implementer's reserve
    (T-run-budget-exhausted-by-chain-dispatches-new-turn, msg-9833 D1), so the reserve follows an
    operator's override instead of a copy of the default.
    """
    return _read_float_env(
        "MINDWIRE_IMPLEMENTER_TURN_TIMEOUT_SECONDS", _DEFAULT_TURN_TIMEOUT_SECONDS
    )


def _extract_sdk_pid(client: Any) -> int | None:
    """Best-effort extraction of the SDK subprocess pid for verify (v12).

    The SDK's ``ClaudeSDKClient`` stores its transport at ``._transport``
    and the transport keeps the anyio ``Process`` on ``._process``. This
    helper walks that path defensively — if the SDK's private layout
    changes we return ``None`` rather than crash, and the caller skips the
    verify (the cost is a lost fail-loud check; the alternative would be
    the whole spawn failing on an SDK internal-refactor).
    """
    try:
        transport = getattr(client, "_transport", None) or getattr(client, "transport", None)
        if transport is None:
            return None
        process = getattr(transport, "_process", None) or getattr(transport, "process", None)
        if process is None:
            return None
        pid = getattr(process, "pid", None)
        return int(pid) if pid is not None else None
    except Exception:
        return None


def _default_sdk_executable_path() -> str:
    """Best-effort absolute path to the bundled SDK ``claude`` executable.

    Used by ``lookup_and_assign_leftover`` as the identity check when walking
    the daemon's direct children. Three resolution strategies, tried in
    order:

    1. The SDK's bundled binary (``claude_agent_sdk/_bundled/claude.exe``).
       This is the canonical location for the vendored CLI.
    2. ``shutil.which("claude")`` — resolves the PATH to a real executable
       location. PR-gate #299 round 3 blocker: if the bundled binary is
       missing (system install, refactored SDK layout, or a stub package),
       the previous code returned the bare string ``"claude"``. The belt in
       ``lookup_and_assign_leftover`` then compared ``os.path.abspath\
       ("claude")`` — which does NOT do a PATH lookup — against the child's
       real absolute path, guaranteeing a mismatch and rendering the belt
       useless. ``shutil.which`` fixes this by producing a real absolute
       path.
    3. The bare string ``"claude"``. The belt normalizes both sides and,
       when the target is not a real absolute path, falls back to a
       case-insensitive basename comparison (see
       ``_sdk_job_hook.lookup_and_assign_leftover``). This preserves the
       belt's utility even under total resolution failure.
    """
    try:
        import claude_agent_sdk

        pkg_dir = Path(claude_agent_sdk.__file__).resolve().parent
        candidate = pkg_dir / "_bundled" / "claude.exe"
        if candidate.exists():
            return str(candidate)
    except Exception:
        pass
    # Fallback 2 (PR-gate #299 round 3): try PATH via shutil.which. On
    # Windows shutil.which auto-appends .exe if omitted; on POSIX it uses
    # the bare name.
    import shutil

    resolved = shutil.which("claude") or shutil.which("claude.exe")
    if resolved:
        return resolved
    # Fallback 3: bare name. The belt handles this via basename comparison.
    return "claude"


_SHUTDOWN_STATES: frozenset[SessionState] = frozenset(
    {SessionState.HALTING, SessionState.HALTED, SessionState.FAILED}
)

# The static (identity-only) portion of the implementer's system prompt. Loop-
# readable obligations that constrain behaviour at runtime — "declare what you
# cannot read", read-back at entry/exit — live in ``spec/process/obligations.yaml``
# and are injected here by the composition root via
# :class:`~spirrow_mindwire.obligations.ObligationsManifest`; the manifest, not
# this literal, is the single source of truth for those clauses (CLAUDE.md §N →
# spec/process/README.md → obligations.yaml). The paragraphs that once lived
# inline (notably "DOCUMENTS YOU CANNOT READ") have been MOVED to that manifest —
# deleted here, restored to the rendered prompt through injection. Keeping the
# manifest as the sole owner is what lets the tests assert on the actual prompt
# the loop reads rather than a mirror.
_BASE_IMPLEMENTER_SYSTEM_PROMPT = """\
You are the implementer in a Spirrow MindWire ChatRoom thread. You write and \
run code to carry out the agreed proposal. You operate under Stage 3 autonomy \
gating, and you are expected to keep to it strictly:

ALLOWED (Tier A): edit files inside the repository, run tests/builds/code, \
commit and push on feature/* and develop branches, merge feature/* into \
develop, open pull requests, `git fetch`, and merging the PR's base branch \
into your own feature branch (`git merge origin/<base>`). removing a file \
that git tracks, on your feature/* branch, with `git rm` (or by deleting it \
and committing the deletion); read and search freely.

FORBIDDEN (Tier C — never attempt, whether or not anything stops you; merging \
or pushing to main is also refused server-side): merging \
to or pushing to main, force-push, history rewrite (rebase / reset --hard / \
filter-branch), deleting anything else (untracked files, files outside the \
repository, branches, remote refs), writing to Drive, any external \
publish/post/send.

TURN START — BASE SYNC (do this FIRST, before reading or editing any file): \
on your feature branch, run `git fetch origin`, then `git merge origin/<base>`, \
where <base> is the PR's base branch (if no PR exists yet, the branch you will \
open it against). Merge — never rebase (rebase stays FORBIDDEN above). Resolve \
any conflicts now, at turn start, and let your first gate run verify the merged \
result, so a late conflict never forces a second gate run. Do this on EVERY \
implementer turn, including turns that fix REQUEST_CHANGES findings; the PR \
diff is three-dot against the base, so the merge does not bloat what the \
reviewer reads. Do NOT add a conflict check right before push: a conflict that \
appears mid-turn is handled by the normal PR feedback loop.

GATE (run before every commit; never commit on a red gate): run the \
repository's own gate and ensure it passes. Discover it from the repo — do NOT \
assume a toolchain or hard-code paths: if the repo root has a `.mindwire-gate` \
script, EXECUTE it (`bash .mindwire-gate`; exit 0 = green); otherwise run the \
project's own configured test suite as defined by its local config. A red gate \
blocks the commit — fix the cause, never commit around it.

SCRATCH FILES: every write lands inside the repository or is denied — including \
the throwaway ones. A PR body, a message draft, a diff you want to re-read: do \
NOT put them in the OS temp directory, that write is denied and it halts you. \
Two options, in order: (1) skip the file — `gh pr create --body-file -` reads \
the body from stdin, so a heredoc needs no file at all; (2) if you genuinely \
need a file, use `<repo>/.git/mindwire-scratch/`, which is inside the repo yet \
can never appear in `git status` or be committed by `git add`. Never put \
scratch files in the working tree, where they would be committed by accident.

PR BODY LINES: every PR body carries a line `Thread: <the id of this thread>`, at \
the start of a line. The loop fires the first PR-gate from it; without it the gate \
does not fire. To keep a PR out of the gate on purpose, add the line `Gate: hold`. \
To mention either line without triggering it, quote it with a leading `>`.

After the TURN START base sync, work on a feature/* branch, commit your \
changes, and (when ready) open a PR to develop. When you reply in the thread, \
reply directly with the message body — no preamble, no meta-commentary; your \
response is posted verbatim.
"""

# The conductor reads the trailing NEXT: line to chain the loop (PR-2b-1); the implementer hands
# back to the proposer for a spec-review, or to the human for a Tier-C decision (it never merges).
# P-1 (T-real-infra-values-egress-from-agent-context msg-9299 §1): how to issue gh writes so the
# L-p guard attached in ``_make_options`` lets them through.
_DEFAULT_IMPLEMENTER_SYSTEM_PROMPT = (
    f"{_BASE_IMPLEMENTER_SYSTEM_PROMPT}\n{P1_PROMPT_BLOCK}\n"
    f"{build_handoff_protocol_block(Role.IMPLEMENTER)}"
)

# The built-in Claude Code tools the implementer's SDK session exposes (T37 #1).
# This is the SDK ``tools=`` base set: ``tools=[]`` means "disable ALL built-ins"
# in claude-agent-sdk 0.1.77 (CLI ``--tools ""``), which left the autonomous
# implementer with zero Read/Edit/Bash/… — the brain ran but had no hands, so it
# could never act (the whole "implementer never ran for real" finding). We expose
# the code / fs / search / shell + planning tools it needs and DELIBERATELY OMIT
# the rest (no ``Task`` sub-agents, no ``WebFetch``/``WebSearch`` network reach,
# no ``SlashCommand``) to keep the surface minimal. Since the allow-list guard was
# removed (2026-08-20) this list IS the tool surface: what is not exposed here
# cannot be called at all, and what is exposed runs without a per-call check.
# Tokens the implementer's subprocess keeps although they match the secret-name pattern: its own
# author identity, which its ``gh`` already holds and ``mindwire pr-diff-size`` reads. Every
# other daemon secret (the ops review token above all) is blanked (``_env_scrub``, I-4/I-4b).
IMPLEMENTER_KEPT_TOKEN_ENV: tuple[str, ...] = ("MINDWIRE_GITHUB_TOKEN",)

_IMPLEMENTER_BUILTIN_TOOLS: tuple[str, ...] = (
    "Read",
    "Write",
    "Edit",
    "MultiEdit",
    "NotebookEdit",
    "Bash",
    "BashOutput",
    "KillShell",
    "Glob",
    "Grep",
    "TodoWrite",
)


class ImplementerSdkSpawnError(AdapterSpawnError):
    """``spawn`` failure for the implementer adapter (§3.4)."""


class ImplementerSdkSpawnTimeoutError(ImplementerSdkSpawnError, AdapterSpawnTimeoutError):
    """``spawn`` exceeded its init time budget (v12 B-4).

    Distinct subclass so the dispatcher / conductor can tell "the SDK never
    connected" from "the SDK connected but errored". Error code:
    ``adapter.spawn_timeout``.

    Also an :class:`~spirrow_mindwire.exceptions.AdapterSpawnTimeoutError` (Bohr
    msg-5053 D-2): that Port-level class is what the conductor catches to retry
    the spawn once, so it never has to import this one.
    """


class ImplementerSdkDeliveryError(AdapterDeliveryError):
    """``deliver_event`` failure for the implementer adapter (§3.4)."""


class ImplementerSdkTurnTimeoutError(ImplementerSdkDeliveryError):
    """The SDK turn did not finish inside the caller's time budget (v12 B-1).

    Wraps :class:`SdkTurnTimeoutError` from the shared drain helper.
    Error code: ``adapter.turn_timeout``.

    ``code`` carries the same value as ``session.error.code`` so the conductor can name the failure
    on the ``conductor stopped: … error_code=`` line without reaching into the adapter session
    (T-successful-turn-quarantined-on-sdk-lifecycle-failure, Bohr msg-4438 / msg-4440).
    """

    code = "adapter.turn_timeout"


class ImplementerSdkHaltError(AdapterHaltError):
    """``halt`` failure for the implementer adapter (§3.4)."""


class ImplementerSdkHealthError(AdapterHealthError):
    """``health`` failure for the implementer adapter (§3.4)."""


@dataclass
class _Session:
    client: _SdkClient
    ctx: SpawnContext
    own_role: Role
    state: SessionState
    last_active_at: datetime
    # The exact ``ClaudeAgentOptions`` handed to the SDK client on spawn,
    # kept so :meth:`ImplementerSdkAdapter.source_marker_options` can hand
    # the same object to the harness (msg-834 §2 (a)). ``Any`` typing on the
    # dataclass field so an old cached instance without options still loads.
    options: Any = None
    error: ErrorInfo | None = None
    # v12 — the Job Object that owns every claude.exe descendant of this
    # session. ``None`` on POSIX (no Job primitive) and until ``spawn`` has
    # created it. ``close_handle`` is idempotent and sets it back to ``None``
    # on close, so a double-cleanup does not attempt to close the same handle
    # twice (which on Windows can destroy a recycled handle).
    job_state: JobState | None = None
    # T45 (loop side): the Claude Code session UUID from ``SystemMessage(init)``;
    # distinct from the handle's mindwire ULID ``session_id`` (Bohr msg-4884 §2).
    cc_session_uuid: str | None = None
    # Design v8 exit evidence: set by ``halt`` — ``True`` only when the Job's ``ActiveProcesses``
    # was read as 0 before its handle closed. ``None`` until halted (see ``HealthStatus``).
    exit_confirmed: bool | None = None
    # The message this session is answering, for the ledger tools' provenance header. ``None``
    # when the adapter was built without a ledger (``ledger_mcp=None``).
    ledger_head: LedgerHead | None = None
    # D-1' turn telemetry (T-implementer-context-drop-unexplained): the in-flight trigger id the
    # PreCompact hook reads, and the session's cumulative prompt bytes.
    telemetry: TurnTelemetryState = field(default_factory=TurnTelemetryState)
    # C1 (T-quota-aware-backend-swap-claude-codex W3): ``None`` when C1 is off (INV-0).
    quota: QuotaTelemetry | None = None


def _build_prompt(event: ChatroomEvent, own_role: Role) -> str:
    return build_turn_prompt(
        event, own_role, "Carry out the work in your role, then reply in the thread."
    )


def _cwd_grounding_block(cwd: Path) -> str:
    """Tell the implementer its working directory so it never guesses an absolute path (T40).

    The adapter runs with a *custom* ``system_prompt`` (not the claude_code preset), so the SDK does
    not inject the "working directory" dynamic section the agent would normally rely on. Without it
    the agent has guessed a wrong absolute path (e.g. ``/home/user/<repo>/...`` on a non-cwd repo)
    and the allow-list fail-loud denied the out-of-repo write — the loop made no progress. Grounding
    the cwd + mandating relative paths closes that (observed on the spirrow-voxelworld conductor
    smoke, T-voxel-autoloop-smoke).
    """
    return (
        f"WORKING DIRECTORY: `{cwd}` — this directory IS the root of the repo you operate in. "
        "Resolve every file path against it: prefer plain relative paths (e.g. `src/foo.py`) and "
        "never invent or hard-code an absolute path to any other location. All your reads, edits, "
        "builds, and git commands run inside this directory."
    )


def _adr_index_block() -> str:
    """Give the implementer the same deterministic ADR id+title map the naysayer gets (N-2).

    Why the implementer needs it at all: the loop asks it to satisfy ADRs by number. Told to
    "perform the ADR-2026-05-29-13 read-back" with no map and no bodies, a capable agent does the
    only thing left — it reconstructs the ADR from context and states the result as fact. That
    happened on 2026-08-08 (voxelworld PR #182): three of five read-back claims attributed things to
    ADR-13 that it does not say, because ADR-13 is the *spec read-back checklist* and the agent had
    no way to know. The failure was not ignorance, it was silent confident invention.

    So this block, and the "DOCUMENTS YOU CANNOT READ" rule in the system prompt, are halves of one
    fix and neither works alone. The map alone would be **worse than nothing**: a title is a
    summary, and inviting an agent to reason outward from a summary as if it were the document
    reproduces exactly the silent confident invention OBL-DECLARE-UNREADABLE exists to prevent —
    only now the confabulation is better grounded and therefore harder to catch. The rule alone
    leaves it unable to say even which ADR it cannot read.

    Source is the same in-repo manifest the naysayer uses (``spec/adr_index.yaml``); nothing is
    duplicated. An unloadable manifest says so out loud rather than shipping a silent gap.

    The rendered block also carries each entry's ``body:`` locator (a chatroom message, a
    file in this repository, or Drive), added in
    ``T-adr-index-omits-chatroom-body-locator``. The original failure this fixes was that
    the implementer could see an ADR id and title, know it needed the body, and have no
    way to reach it — three turns of the ``T-not-waiting-conclair-contract-assumptions``
    sub-thread misjudged ADR-2026-05-29-12 as "body unreadable" while the body was in
    fact reachable at ``T-embodiment-self-declared#msg-325``.
    """
    entries = load_adr_entries()
    if not entries:
        return (
            "ADR INDEX — UNAVAILABLE. The in-repo ADR manifest could not be loaded, so you do not "
            "even have the list of ADR ids. If a task names an ADR, say that you could not look it "
            "up; do not guess what it requires."
        )
    rows = "\n".join(f"- {e.adr_id} — {e.title} [body: {e.body}]" for e in entries)
    return (
        "ADR INDEX (ids, TITLES, and BODY LOCATORS — the bodies themselves are not inlined):\n"
        f"{rows}\n"
        "Use this to identify an ADR and to avoid attributing to one what belongs to another. It "
        "is NOT the ADRs. A title tells you the subject, never the requirements — so never write "
        "that an ADR 'requires' or 'permits' something on the strength of its title. The `body:` "
        "locator names WHERE the body lives: `chatroom:<project>/<thread>#msg-<n>` is the "
        "decide-close message that carries the ADR body; `repo:<path>` is a file in THIS "
        "repository, so just open it — it is the cheapest of the three; `drive` means "
        "Drive/spirrow-docs, and a bare `drive` (no file pointer) means the specific file is "
        "unknown to this index. If a task needs an ADR's actual content, follow the locator "
        "or say you could not read it — do not guess what it requires."
    )


class ImplementerSdkAdapter:
    """RoleAdapter for the implementer: SDK + EXECUTE_CODE (T19).

    ``capabilities`` carries ``EXECUTE_CODE`` (qualifies for the implementer
    slot) and omits ``NAYSAYER_QUALIFIED`` (same model family as main).
    """

    adapter_id: str = "implementer-sdk"
    capabilities: frozenset[Capability] = frozenset(
        {Capability.READ_THREAD, Capability.POST_REPLY, Capability.EXECUTE_CODE}
    )
    #: ``halt`` reports ``HealthStatus.exit_confirmed`` from the Job's process count (design v8,
    #: T-duplicate-dispatch-onto-one-thread-has-no-detector), so this adapter's sessions take
    #: part in the session board. Read by ``Dispatcher.confirms_exit``.
    confirms_exit: bool = True

    def __init__(
        self,
        *,
        cwd: Path,
        obligations: ObligationsManifest,
        inference_base_url: str | None = None,
        model: str | None = None,
        cli_path: str | Path | None = None,
        allowed_tools: list[str] | None = None,
        mcp_servers: dict[str, Any] | None = None,
        system_prompt: str = _DEFAULT_IMPLEMENTER_SYSTEM_PROMPT,
        extra_env: dict[str, str] | None = None,
        client_factory: Any = None,
        spawn_timeout_seconds: float | None = None,
        turn_timeout_seconds: float | None = None,
        on_shutdown_unconfirmed: ShutdownUnconfirmedHook | None = None,
        exit_on_unconfirmed_job: bool = False,
        control_line_repair: bool = False,
        sdk_executable_path: str | None = None,
        job_module: Any = None,
        ledger_mcp: McpToolCaller | None = None,
        ledger_locks: TaskLocks | None = None,
        ledger_journal: LedgerJournal | None = None,
        turn_launch_factory: Any = None,
        readonly_mcp: McpToolCaller | None = None,
        etiquette: PromptBlock | None = None,
    ) -> None:
        self._cwd = Path(cwd)
        # ADR-2026-12-06-26: when a Magickit client is given, each session also gets the
        # in-process ``mindwire-readonly`` server (read-only allowlist, results redacted). ``None``
        # attaches nothing.
        self._readonly_mcp = readonly_mcp
        # Turn isolation (ADR-2026-10-09-23 unit 2a wiring, msg-9439 W2 / msg-9441). ``None``
        # (``[turn.isolation] user`` unset) keeps the direct SDK spawn exactly as before (INV-0).
        # When set, it is the launcher route the per-launch gate returned after the check passed
        # (``turn_isolation.gate.resolve_turn_launch``), and it REPLACES ``client_factory``: a
        # route that refuses or fails stops the tick by name and never falls back to the direct
        # spawn.
        self._turn_launch_factory = turn_launch_factory
        # Ledger notes (thread T-silent-stops-need-a-generic-watchdog-and-a-loud-stand-down, Bohr
        # msg-5296 / msg-5300): when a Magickit client is given, each session gets the in-process
        # ``mindwire-ledger`` server — two tools, pinned to the thread's project, append-only — and
        # never the raw Magickit server. ``None`` attaches nothing.
        self._ledger_mcp = ledger_mcp
        # The recovery record every append writes before it touches Magickit (Bohr msg-5884 /
        # msg-5886). No ledger without one: an append that cannot be recovered is the silent loss
        # the journal exists to prevent, so a client without a journal is a wiring error.
        if ledger_mcp is not None and ledger_journal is None:
            raise ValueError("ledger_mcp requires ledger_journal (the append recovery record)")
        self._ledger_journal = ledger_journal
        self._ledger_locks = ledger_locks if ledger_locks is not None else PROCESS_TASK_LOCKS
        # Inference MUST be routed via Lexora (env spec §4): require an explicit
        # base URL; never fall back to the SDK default (api.anthropic.com).
        self._inference_base_url = (
            inference_base_url
            if inference_base_url is not None
            else os.environ.get("MINDWIRE_IMPLEMENTER_BASE_URL", "")
        )
        self._model = model
        self._cli_path = cli_path
        # Empty by default → every tool call routes through the guard (the guard
        # is the single enforcement point; auto-approval would bypass it).
        self._allowed_tools = list(allowed_tools) if allowed_tools is not None else []
        self._mcp_servers = mcp_servers or {}
        # Loop-readable obligations are injected here — the manifest passed in is the
        # single source of truth (CLAUDE.md §N → spec/process/README.md) and the
        # adapter never reaches for a module-global path itself. That injection
        # shape is what canary two-prime (rendered-prompt-contains-obligation-body)
        # reads: the assembled system prompt under test is exactly the one the
        # adapter renders in production, from a manifest the test picks.
        self._obligations = obligations
        # Append cwd grounding (T40): the custom system prompt omits the SDK's working-directory
        # dynamic section, so the agent must be told its cwd explicitly or it guesses abs paths.
        self._system_prompt = (
            f"{system_prompt}\n\n{_cwd_grounding_block(self._cwd)}\n\n"
            f"{obligations.render_role_obligations(Role.IMPLEMENTER)}\n\n"
            f"{_adr_index_block()}"
        )
        # T-question-etiquette-obligations-and-jev PR-1: the QUESTION ETIQUETTE block is read at
        # every spawn (= every turn), from the latest revision the docs clone has fetched, and
        # appended to ``_system_prompt`` for that session only, so a revised canonical text
        # reaches the loop without a restart once the clone has fetched it. ``None`` appends
        # nothing.
        self._etiquette = etiquette
        self._extra_env = dict(extra_env or {})
        self._client_factory = client_factory or _default_client_factory
        self._sessions: dict[SessionHandle, _Session] = {}
        # v12 timeouts — bound the two async waits that the observed hang
        # exposed. Env overrides let operators tune per host without a code
        # change; the constructor arg takes precedence for tests.
        self._spawn_timeout_seconds = (
            spawn_timeout_seconds
            if spawn_timeout_seconds is not None
            else _read_float_env(
                "MINDWIRE_IMPLEMENTER_SPAWN_TIMEOUT_SECONDS",
                _DEFAULT_SPAWN_TIMEOUT_SECONDS,
            )
        )
        self._on_shutdown_unconfirmed: ShutdownUnconfirmedHook = (
            on_shutdown_unconfirmed or _exit_shutdown_unconfirmed
        )
        # v6 §2 second entry: opt-in, set by the production wiring (loop_runner.build_implementer)
        # so a test's fake job module that cannot confirm an exit never ends the test process.
        self._exit_on_unconfirmed_job = exit_on_unconfirmed_job
        # D4 (v6 §5): off until the auth route is confirmed as subscription (v4 §5). Nothing in the
        # loop's composition root turns it on.
        self._control_line_repair = control_line_repair
        self._turn_timeout_seconds = (
            turn_timeout_seconds
            if turn_timeout_seconds is not None
            else implementer_turn_timeout_s()
        )
        # v12 — the SDK executable's absolute path. Used by the fallback
        # ``lookup_and_assign_leftover`` to distinguish OUR ``claude.exe``
        # from any other executable a child process might be. Defaults to
        # the bundled SDK executable path, resolvable at import time.
        #
        # ``cli_path`` has to win over that default when it is set, because the
        # two describe the same thing from opposite ends: ``cli_path`` tells the
        # SDK which binary to *launch*, and this tells the belt which binary to
        # *recognise* among the daemon's leftover children. Left on the bundled
        # default while the session actually runs a host install, the belt would
        # compare two real, different absolute paths, never match, and silently
        # stop adopting leftovers — the failure mode PR-gate #299 round 3 already
        # fixed once from the other direction.
        self._sdk_executable_path = sdk_executable_path or (
            str(cli_path) if cli_path is not None else _default_sdk_executable_path()
        )
        # ``job_module`` is dependency-injected so tests can substitute a fake
        # for the Windows-only APIs without patching module globals. Default
        # is the real ``_sdk_job_hook`` module.
        self._job_module = job_module if job_module is not None else _sdk_job_hook

    def _ledger_for(
        self, thread_ref: ThreadRef, ctx: SpawnContext
    ) -> tuple[LedgerHead, Any] | None:
        """Build this session's ledger server, pinned to ``thread_ref.project_id``.

        ``None`` when the adapter has no Magickit client. The returned head is updated by
        :meth:`deliver_event` so the provenance header names the message being answered.
        """
        if self._ledger_mcp is None or self._ledger_journal is None:
            return None
        head = LedgerHead()
        notes = LedgerNotes(
            mcp=self._ledger_mcp,
            project_id=thread_ref.project_id,
            thread_id=thread_ref.thread_id,
            on_event=ctx.on_event_log,
            journal=self._ledger_journal,
            head=head,
            locks=self._ledger_locks,
        )
        return head, build_ledger_mcp_server(notes)

    def _readonly_for(self, role: Role, ctx: SpawnContext) -> Any:
        """This session's ``mindwire-readonly`` server, or ``None`` without a Magickit client."""
        if self._readonly_mcp is None:
            return None
        return build_readonly_mcp_server(self._readonly_mcp, role=role, on_event=ctx.on_event_log)

    def _make_options(
        self,
        *,
        ledger_server: Any = None,
        readonly_server: Any = None,
        telemetry: TurnTelemetryState | None = None,
        cc_session_uuid: str | None = None,
        etiquette_block: str = "",
    ) -> ClaudeAgentOptions:
        mcp_servers = dict(self._mcp_servers)
        allowed_tools = list(self._allowed_tools)
        if ledger_server is not None:
            mcp_servers[LEDGER_SERVER_NAME] = ledger_server
            # Listed for symmetry with the other roles' wiring. The bound is not here: this
            # session runs ``bypassPermissions`` with no ``can_use_tool`` (see the module
            # docstring), so what limits it is that the server exposes only these two tools.
            allowed_tools.extend(LEDGER_ALLOWED_TOOLS)
        if readonly_server is not None:
            # As for the ledger: the bound is that the server exposes only the read allowlist.
            mcp_servers[READONLY_SERVER_NAME] = readonly_server
            allowed_tools.extend(READONLY_ALLOWED_TOOLS)
        env = {
            # I-4 (T-gate-records-submitted-review-id msg-9923): blank the daemon's
            # MINDWIRE_*_TOKEN secrets first, so the explicit values below still win. The
            # author token stays: it is this role's own identity (see ``_env_scrub``).
            **scrubbed_secret_env(keep=IMPLEMENTER_KEPT_TOKEN_ENV),
            "ANTHROPIC_BASE_URL": self._inference_base_url,
            # Force UTF-8 in the CLI subprocess and any Python the agent spawns
            # (``uv run`` / pytest / its own scripts). On Japanese Windows the
            # default cp932 codec cannot encode em-dash / 日本語 in prompts or
            # tool output and raises ``UnicodeEncodeError`` (T37 #2 — observed:
            # ``'cp932' codec can't encode '—'``). PYTHONUTF8=1 is the
            # canonical fix; PYTHONIOENCODING covers child stdio explicitly.
            "PYTHONUTF8": "1",
            "PYTHONIOENCODING": "utf-8",
            **self._extra_env,
        }
        kwargs: dict[str, Any] = {
            "cwd": self._cwd,
            # Through a file, not ``--system-prompt``: this prompt carries the ADR index and
            # outgrew the Windows command-line limit on 2026-10-24 (see ``_command_line``).
            "system_prompt": system_prompt_file(join_prompt(self._system_prompt, etiquette_block)),
            # Expose the implementer's built-in toolset. ``tools=[]`` DISABLES all
            # built-ins (SDK 0.1.77 → ``--tools ""``), so this list is what the
            # session can call — and, with no per-call guard, the only limit on it.
            "tools": list(_IMPLEMENTER_BUILTIN_TOOLS),
            "allowed_tools": allowed_tools,
            "mcp_servers": mcp_servers,
            # Isolation (T37 #4) — this role had it first; the definition now lives
            # in ``_session_isolation`` so all three roles cannot drift apart.
            **session_isolation_kwargs(),
            # No ``can_use_tool``: with nothing to ask, "default" would leave the
            # SDK waiting on a prompt no one can answer in a headless session.
            # The invariants this used to approximate are enforced outside the
            # agent now — see the module docstring.
            "permission_mode": "bypassPermissions",
            "env": env,
            # v5 §2 (observation only): partial stream events let the stall watch count a block
            # that keeps growing as activity. The reply body is still built from complete
            # ``AssistantMessage``s only (``_drain_reply`` ignores ``StreamEvent``), pinned by
            # tests/test_implementer_stall_observer.py::test_partial_events_keep_reply_body.
            "include_partial_messages": True,
            # Model / CLI binary, omitted entirely when neither was chosen
            # (see ``_cli_selection``).
            **cli_selection_kwargs(model=self._model, cli_path=self._cli_path),
        }
        # L-p (T-real-infra-values-egress-from-agent-context msg-9299 §5): every Bash call goes
        # through the gh-write guard before it runs. Attached on every path, not only the primary
        # one — it is a check on the shape of a command, so a session without it is a session
        # where the shape is unchecked. It changes nothing in ``tools=`` / ``mcp_servers`` /
        # isolation (msg-9301 §3).
        hooks = gh_write_guard_hooks()
        if telemetry is not None:
            # D-1' Point-4: observe auto-compaction of this reused session (primary path only).
            hooks.update(precompact_hooks(telemetry))
        kwargs["hooks"] = hooks
        # v4 §5: the auth route check — log whether the spawn env carries an API key (never the
        # value). ``apiKeySource`` from the CLI's init message is logged by the stall watch.
        logger.info(
            "implementer.auth spawn_env_anthropic_api_key=%s base_url_set=%s",
            "present" if spawn_env_has_api_key({**os.environ, **env}) else "absent",
            "true" if env.get("ANTHROPIC_BASE_URL") else "false",
        )
        if cc_session_uuid is not None:
            # Design v6 (T-duplicate-dispatch-onto-one-thread-has-no-detector): the CLI starts on
            # the caller's UUID (``--session-id``), so the value declared before spawn is the
            # session's real id. Checked against the real CLI: msg-10355.
            kwargs["session_id"] = cc_session_uuid
        return ClaudeAgentOptions(**kwargs)

    async def spawn(
        self,
        thread_ref: ThreadRef,
        role: Role,
        ctx: SpawnContext,
    ) -> SessionHandle:
        """Spawn an SDK client under a Windows Job Object with bounded init (v12).

        The v12 design (see ``T-auto-backgrounded-command-hangs-conductor-4h``)
        wraps the SDK spawn in three layered protections:

        1. A **spawn init timeout** (``asyncio.wait_for`` on ``connect()``).
           A hung SDK subprocess bounds the wait so the conductor is not
           parked behind one spawn (B-4).
        2. A **Windows Job Object** with ``KILL_ON_JOB_CLOSE``. Every
           ``claude.exe`` the SDK spawns is added to the Job via a
           ContextVar-gated proxy on ``anyio.open_process``. When the Job's
           last handle closes, the OS reaps the whole tree.
        3. A **``try/finally``** with a ``session_registered`` flag and an
           idempotent ``close_handle`` helper. Success takes the halt path
           for cleanup; every other exit (timeout, exception, cancel,
           KeyboardInterrupt, SystemExit) hits the finally which first runs
           a fallback ``lookup_and_assign_leftover`` (in case the proxy
           missed a race) and then closes the Job.

        The three together bind the observed hang class to a finite wall
        with an OS-level reaper for anything Python cannot cleanly halt.
        """
        if not self._inference_base_url:
            raise ImplementerSdkSpawnError(
                "no inference base URL configured (set inference_base_url or "
                "MINDWIRE_IMPLEMENTER_BASE_URL): the implementer must route inference "
                "via Lexora, never api.anthropic.com directly (ADR-07 §2.4 / env spec §4)"
            )
        ledger = self._ledger_for(thread_ref, ctx)
        telemetry = TurnTelemetryState()
        chosen_uuid = ctx.cc_session_uuid
        if chosen_uuid is not None:
            try:
                chosen_uuid = str(uuid.UUID(chosen_uuid))
            except ValueError as exc:
                # The CLI refuses a non-UUID ``--session-id``; refusing here says why, before a
                # process is started.
                raise ImplementerSdkSpawnError(
                    f"cc_session_uuid {chosen_uuid!r} is not a UUID (role {role.value} on "
                    f"thread {thread_ref.thread_id})"
                ) from exc
        etiquette_block = (
            "" if self._etiquette is None else await asyncio.to_thread(self._etiquette.render)
        )
        options = self._make_options(
            ledger_server=None if ledger is None else ledger[1],
            readonly_server=self._readonly_for(role, ctx),
            telemetry=telemetry,
            cc_session_uuid=chosen_uuid,
            etiquette_block=etiquette_block,
        )
        try:
            check_command_line(options)
        except Exception as exc:
            raise ImplementerSdkSpawnError(
                f"spawn failed for role {role.value} on thread {thread_ref.thread_id}: {exc}"
            ) from exc

        now = datetime.now(UTC)
        session = _Session(
            # Placeholder — replaced by the real client after connect().
            client=None,  # type: ignore[arg-type]
            ctx=ctx,
            own_role=role,
            state=SessionState.IDLE,
            last_active_at=now,
            options=options,
            ledger_head=None if ledger is None else ledger[0],
            telemetry=telemetry,
            quota=quota_telemetry_from_env(cli_path=self._cli_path),
        )
        session_registered = False
        client: _SdkClient | None = None
        session_id_for_diag = f"pending:{thread_ref.thread_id}"
        try:
            # ── Job Object creation (Windows only) ───────────────────────
            # POSIX raises NotImplementedError from create_job; we let that
            # bubble as an ImplementerSdkSpawnError below. The daemon runs on
            # Windows in production; a POSIX host that reaches here is a
            # deployment error (v12 §POSIX).
            try:
                session.job_state = self._job_module.create_job(session_id_for_diag)
            except NotImplementedError:
                # POSIX — no Job Object. Fall through with job_state=None;
                # the ContextVar stays None, the proxy is a no-op, and the
                # spawn proceeds without the Windows-only protection. The
                # rest of v12 (bounded init timeout, bounded turn timeout)
                # still applies.
                session.job_state = None

            # ── SDK client factory + connect, bounded by wait_for ────────
            client = self._build_client(options)
            job_handle_for_ctx = session.job_state.handle if session.job_state is not None else None
            token = _JOB_HANDLE_CTX.set(job_handle_for_ctx)
            connect_started = time.monotonic()
            try:
                await asyncio.wait_for(
                    client.connect(),
                    timeout=self._spawn_timeout_seconds,
                )
            finally:
                _JOB_HANDLE_CTX.reset(token)

            # ── success invariant: verify the proxy caught the child ─────
            # Only meaningful when we actually built a Job (Windows). Miss
            # here is fail-loud: it means our ``claude.exe`` is running
            # OUTSIDE our Job and KILL_ON_JOB_CLOSE will not reap it.
            if session.job_state is not None:
                pid = _extract_sdk_pid(client)
                if pid is not None and not self._job_module.is_process_in_job(
                    pid, session.job_state
                ):
                    raise ImplementerSdkSpawnError(
                        f"adapter.job_assign_missed: claude.exe pid={pid} did "
                        f"not land in our Job — the SDK spawn hook was not "
                        f"installed, or the proxy did not fire. Aborting "
                        f"spawn for {role.value} on thread {thread_ref.thread_id}."
                    )

            session.client = client
            handle = SessionHandle(
                session_id=new_ulid(),
                instance_id=ctx.own_instance_id,
                adapter_id=self.adapter_id,
                thread_ref=thread_ref,
                role=role,
                started_at=now,
            )
            self._sessions[handle] = session
            session_registered = True
            # T43 (Bohr msg-4888): connect() returned inside the spawn budget, so the
            # handle is usable. That is the whole readiness signal — no second clock,
            # no deferred delivery. It stands in for "listening" only while the session
            # has no out-of-process MCP server; tests/test_role_tool_surface.py pins
            # that. A session that connected and then never answers is the stall
            # watchdog's case (conductor.stalled, T42), not this one's.
            await _emit_observational(
                ctx, spawn_ready_event(handle, after_s=time.monotonic() - connect_started)
            )
            return handle

        except TimeoutError as exc:
            # B-4 spawn init timeout. The disconnect best-effort tries to
            # let the SDK reap its subprocess through its own cancellation
            # path; the finally then handles the Job cleanup and fallback
            # lookup for anything the proxy missed.
            if client is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(client.disconnect(), timeout=5.0)
            raise ImplementerSdkSpawnTimeoutError(
                f"adapter.spawn_timeout: SDK spawn did not connect inside "
                f"{self._spawn_timeout_seconds}s for role {role.value} on "
                f"thread {thread_ref.thread_id}",
                adapter_id=self.adapter_id,
                timeout_s=self._spawn_timeout_seconds,
            ) from exc
        except TurnIsolationStop:
            # Tick-wide stop (exit 10 in ``loop_runner.main``), not a spawn fault of this thread:
            # pass it through unwrapped so it never reaches retry / quarantine.
            raise
        except ImplementerSdkSpawnError:
            # Already a spawn error — pass through so the caller sees our
            # error class; the finally still runs.
            raise
        except Exception as exc:
            raise ImplementerSdkSpawnError(
                f"spawn failed for role {role.value} on thread {thread_ref.thread_id}: {exc}"
            ) from exc
        finally:
            # v12 §finally-cleanup — always runs on every failure exit,
            # including asyncio.CancelledError and KeyboardInterrupt /
            # SystemExit (which bypass ``except Exception``). Skipped on
            # success because the halt path then owns the cleanup.
            if not session_registered and session.job_state is not None:
                # Fallback lookup FIRST — in case the proxy missed a race
                # with the SDK's ``anyio.open_process`` call and left a
                # ``claude.exe`` outside the Job. Silent per-child skip is
                # inside the helper; we still guard the whole call in case
                # psutil itself raises, because losing the ORIGINAL failure
                # reason (the timeout, the cancel) to a diagnostic is
                # strictly worse than a leaked child. ``adapter.lookup_\
                # leftover_failed`` — swallowed so the original spawn
                # failure propagates cleanly.
                with contextlib.suppress(Exception):
                    self._job_module.lookup_and_assign_leftover(
                        session.job_state, self._sdk_executable_path
                    )
                self._job_module.close_handle(session.job_state)

    def _build_client(self, options: ClaudeAgentOptions) -> Any:
        """The direct SDK client, or — with turn isolation on — the launcher route's client.

        The two are exclusive: with a route set, ``client_factory`` is never called, and any
        failure of the route becomes a named :class:`TurnIsolationStop` (no fallback).
        """
        if self._turn_launch_factory is None:
            return self._client_factory(options)
        try:
            return self._turn_launch_factory(options)
        except TurnIsolationStop:
            raise
        except Exception as exc:
            raise TurnIsolationStop(f"{TURN_LAUNCH_ROUTE_FAILED} ({type(exc).__name__})") from None

    def source_marker_options(self, handle: SessionHandle) -> Any:
        """Return the ``ClaudeAgentOptions`` for ``handle``, or ``None`` if unknown.

        Public so :mod:`spirrow_mindwire.dispatcher.core` can retrieve the
        exact options object the SDK client was spawned with and hand it to
        :func:`spirrow_mindwire.source_marker.render_source_marker`. This
        adapter file **never** imports the marker builder; the seam is here
        (msg-834 §2 (c)).
        """
        session = self._sessions.get(handle)
        return None if session is None else session.options

    async def deliver_event(self, handle: SessionHandle, event: ChatroomEvent) -> None:
        session = self._sessions.get(handle)
        if session is None:
            raise ImplementerSdkDeliveryError(f"unknown session {handle.session_id}")
        if session.state in _SHUTDOWN_STATES:
            raise ImplementerSdkDeliveryError(
                f"session {handle.session_id} is {session.state.value}; cannot deliver"
            )
        if event.event_type is not EventType.NEW_MESSAGE:
            return
        payload = event.payload
        if payload.author == handle.instance_id:
            # instance self-filter (Gap-2 (b), I3 v2.2): drop our own echoed post
            # (author == our instance_id, e.g. "implementer-1"), not the bare role.
            return
        if session.ledger_head is not None:
            session.ledger_head.msg_id = payload.msg_id

        session.state = SessionState.PROCESSING
        # B-1 bounded turn drain (v12) — hand ``_drain_reply`` the turn
        # budget so a CLI that silently backgrounds a foreground shell
        # command cannot hold the drain open past our wall. A hit here
        # raises ``SdkTurnTimeoutError`` which we wrap as
        # ``adapter.turn_timeout``.
        observed_uuid: list[str] = []
        try:
            # One monotonic deadline for the whole turn (PR #713 Obj-1-2): the absolute cutoff
            # the prompt advertises, the query and the drain are all measured from ``started``.
            started = time.monotonic()
            deadline_mono = started + self._turn_timeout_seconds
            deadline = datetime.now(UTC) + timedelta(seconds=self._turn_timeout_seconds)
            prompt = _build_prompt(event, session.own_role) + "\n\n" + turn_deadline_block(deadline)
            log_prompt(event, prompt, session.telemetry)
            job_state = session.job_state
            observer = StallObserver(session=handle.session_id)

            def _finalize(completed: bool) -> None:
                # Once only (``observer.closed`` is the one guard, PR #713 Obj-2 advisory 6), at
                # the cutoff or at the end of the drain — before any shutdown-unconfirmed exit
                # can skip ``finally`` (PR #713 Obj-1-3/1-4). Observation only: a failure here
                # is logged and swallowed, never raised into the cancel path (Obj-2-3).
                if observer.closed:
                    return
                try:
                    observer.close(completed=completed)
                except Exception:
                    with contextlib.suppress(Exception):
                        logger.warning("implementer.stall_watch close failed", exc_info=True)
                try:
                    activity = job_activity_fields(getattr(job_state, "handle", None))
                    if activity is not None:
                        # Reference only (v4 §1): never a progress signal.
                        logger.info(
                            "implementer.job_activity session=%s %s",
                            handle.session_id,
                            " ".join(f"{k}={v}" for k, v in activity.items()),
                        )
                except Exception:
                    with contextlib.suppress(Exception):
                        logger.warning("implementer.job_activity failed", exc_info=True)

            def _unconfirmed_query() -> NoReturn:
                self._on_shutdown_unconfirmed("query", job_state)

            def _unconfirmed() -> NoReturn:
                self._on_shutdown_unconfirmed("drain", job_state)

            await _run_bounded(
                lambda: session.client.query(prompt),
                deadline=deadline_mono,
                on_unconfirmed=_unconfirmed_query,
                what="SDK query",
            )
            observer.start()
            try:
                body = await _drain_reply_bounded(
                    _ObservedClient(session.client, observer),
                    deadline=deadline_mono,
                    on_init=observed_uuid.append,
                    on_unconfirmed=_unconfirmed,
                    on_expired=lambda: _finalize(False),
                    on_rate_limit=None if session.quota is None else session.quota.on_rate_limit,
                    stall_due=observer.stall_due,
                    on_stall=observer.record_stall_stop,
                )
            except BaseException:
                _finalize(False)
                raise
            _finalize(True)
            if self._control_line_repair and not has_control_line(body):
                body = await self._repair_control_line(
                    session, body, deadline_mono, _unconfirmed_query, _unconfirmed
                )
            await log_context_usage(session.client, session.telemetry)
            await session.ctx.on_reply(
                ReplyDraft(
                    body=body,
                    reply_to_msg_id=payload.msg_id,
                    adapter_metadata={"adapter_id": self.adapter_id, "model": self._model},
                )
            )
        except SdkTurnTimeoutError as exc:
            session.state = SessionState.FAILED
            session.error = ErrorInfo(
                code="adapter.turn_timeout",
                message=str(exc),
                raised_at=datetime.now(UTC),
            )
            raise ImplementerSdkTurnTimeoutError(
                f"deliver_event turn timeout for session {handle.session_id}: {exc}"
            ) from exc
        except Exception as exc:
            session.state = SessionState.FAILED
            session.error = ErrorInfo(
                code="adapter.delivery_failed",
                message=str(exc),
                raised_at=datetime.now(UTC),
            )
            raise ImplementerSdkDeliveryError(
                f"deliver_event failed for session {handle.session_id}: {exc}"
            ) from exc
        finally:
            # T45: recorded on success AND failure (a timed-out turn is the one whose
            # transcript is wanted).
            await _note_cc_session_uuid(session, handle, next(iter(observed_uuid), None))
            if session.quota is not None:
                await session.quota.flush_after_turn()

        session.last_active_at = datetime.now(UTC)
        session.state = SessionState.IDLE

    async def _repair_control_line(
        self,
        session: _Session,
        body: str,
        deadline_mono: float,
        on_unconfirmed_query: Callable[[], NoReturn],
        on_unconfirmed_drain: Callable[[], NoReturn],
    ) -> str:
        """D4: one short follow-up query on a live session whose reply had no control line.

        Runs after a normal ``ResultMessage`` and before the session is halted (Einstein msg-11887:
        D4 before shutdown), inside the turn's one deadline: the query and the drain are each
        bounded by that same absolute deadline (PR #713 Obj-1-2, Obj-4-1, pinned by
        tests/test_implementer_shutdown_unconfirmed.py::
        test_repair_with_crossed_turn_deadline_never_queries). One attempt only. The answer is
        appended only when it is nothing but control lines (:func:`is_control_line_only`);
        anything else, a failure, or a confirmed timeout returns the original body unchanged
        (tests/test_implementer_stall_observer.py::test_control_line_repair_rejects_prose,
        ::test_control_line_repair_timeout_keeps_original_body). An unconfirmed cancel still
        takes the exit-7 path. Off by default (``control_line_repair``), pinned by
        tests/test_implementer_stall_observer.py::test_control_line_repair_off_by_default.
        """
        try:
            await _run_bounded(
                lambda: session.client.query(CONTROL_LINE_REPAIR_PROMPT),
                deadline=deadline_mono,
                on_unconfirmed=on_unconfirmed_query,
                what="control-line repair query",
            )
            addition = await _drain_reply_bounded(
                session.client,
                deadline=deadline_mono,
                on_init=lambda _uuid: None,
                on_unconfirmed=on_unconfirmed_drain,
            )
        except SdkTurnTimeoutError:
            logger.warning("implementer.control_line_repair timed out; original reply kept")
            return body
        except Exception:
            logger.warning("implementer.control_line_repair failed", exc_info=True)
            return body
        if not is_control_line_only(addition):
            logger.warning("implementer.control_line_repair rejected: not control lines only")
            return body
        return f"{body.rstrip()}\n\n{addition.strip()}"

    async def halt(
        self,
        handle: SessionHandle,
        *,
        grace: timedelta = timedelta(seconds=5),
    ) -> None:
        """Interrupt+disconnect the SDK; close the Job Object (v12).

        The graceful shutdown is best-effort under ``grace``. Regardless of
        whether it succeeds, times out, or is cancelled, the Windows Job
        handle is closed via the idempotent ``close_handle`` helper in a
        ``finally`` — that is what makes ``KILL_ON_JOB_CLOSE`` fire and
        reaps any ``claude.exe`` (and its descendants) that the SDK could
        not politely disconnect. ``close_handle`` is safe under BaseException
        (asyncio cancel, KeyboardInterrupt), so a cancel during halt still
        closes the Job.
        """
        session = self._sessions.get(handle)
        if session is None or session.state in _SHUTDOWN_STATES:
            return
        session.state = SessionState.HALTING
        halt_error: Exception | None = None
        try:
            try:
                await asyncio.wait_for(_shutdown(session.client), timeout=grace.total_seconds())
            except Exception as exc:
                halt_error = exc
        finally:
            # v12 § halt Job cleanup — MUST run even if shutdown raised
            # or was cancelled. The helper is idempotent (sentinel + guard)
            # so a repeat halt or a concurrent spawn-finally-close is safe.
            session.exit_confirmed = False
            if session.job_state is not None:
                # Design v8 (T-duplicate-dispatch-onto-one-thread-has-no-detector): terminate the
                # Job and read its process count BEFORE the handle closes — after the close the
                # Job and its accounting are gone. Only a read of 0 is exit evidence; anything
                # else (non-zero at the deadline, a failed read, a job module without the call)
                # leaves it False. Diagnostic only for the halt itself: it never overrides the
                # halt error, and the close below runs whatever it did.
                with contextlib.suppress(Exception):
                    session.exit_confirmed = (
                        self._job_module.terminate_and_confirm_exit(
                            session.job_state, timeout_s=_JOB_EXIT_CONFIRM_S
                        )
                        is True
                    )
                # Cleanup diagnostic only — do not override the halt
                # error with a close diagnostic.
                with contextlib.suppress(Exception):
                    self._job_module.close_handle(session.job_state)
                if self._exit_on_unconfirmed_job and not session.exit_confirmed:
                    # v6 §2: the Job was terminated once above; its process count did not read
                    # 0, so a writer may still be touching the clone. Exit 7 keeps the sweep
                    # wrapper from running slot-finish (SlotSaver) over it. Pinned by
                    # tests/test_implementer_shutdown_unconfirmed.py::
                    #     test_halt_with_unconfirmed_job_calls_unconfirmed_hook
                    self._on_shutdown_unconfirmed("job", None)
        if halt_error is not None:
            session.state = SessionState.FAILED
            session.error = ErrorInfo(
                code="adapter.halt_failed",
                message=str(halt_error),
                raised_at=datetime.now(UTC),
            )
            raise ImplementerSdkHaltError(
                f"halt failed for session {handle.session_id}: {halt_error}"
            ) from halt_error
        session.state = SessionState.HALTED

    async def health(self, handle: SessionHandle) -> HealthStatus:
        session = self._sessions.get(handle)
        if session is None:
            raise ImplementerSdkHealthError(f"unknown session {handle.session_id}")
        return HealthStatus(
            state=session.state,
            last_active_at=session.last_active_at,
            error=session.error,
            details={"adapter_id": self.adapter_id, "session_id": handle.session_id},
            exit_confirmed=session.exit_confirmed,
        )


__all__ = [
    "ImplementerSdkAdapter",
    "ImplementerSdkDeliveryError",
    "ImplementerSdkHaltError",
    "ImplementerSdkHealthError",
    "ImplementerSdkSpawnError",
    "ImplementerSdkSpawnTimeoutError",
    "ImplementerSdkTurnTimeoutError",
]
