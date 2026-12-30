"""The executor selector on the Conductor's local dispatch path (ADR-23 §7 (d), unit 4a-2).

:class:`LocalExecutorGate` is what :class:`~spirrow_mindwire.dispatcher.core.Dispatcher` asks,
right after the clone guard passed and before anything else touches the clone, whether this turn
runs here. It builds the one local :class:`~.select.Observation` from that guard result (same
tick, no Magickit call — §7 (d)) and runs :func:`~.select.select_executor` on the ledger. With no
``[executors]`` the ledger is the implicit one (this machine, ``*``, slots 1, local), so the
answer is always :class:`~.select.Dispatch` and the turn runs exactly as before (INV-0).

Any other outcome raises :class:`ExecutorNotSelectedError` before the pin write, so the clone is
left as found (e.g. a ``REQUIRES:`` line the local row does not satisfy). Turning that into a park
reason / a remote turn request is 4c-3's (D5); until then it fails loudly.

Remote executors (unit 4c-2, msg-12450 / 12452). When the ledger has ``transport = "remote"``
rows, the selector also gets their observations, read from Magickit's dynamic reports
(:mod:`.report_http`), so the ``no_match_since`` / ``offline_since`` timers run on them. The
version a remote executor must report is the ``executor/v*`` tag the Conductor's own checkout is
on (D11); with no such tag ``remote_enabled`` is false and a candidate only a remote can take
waits ``remote_disabled``. A :class:`~.select.Dispatch` to a remote executor creates no request
in 4c-2: it is logged at WARNING and refused with :class:`ExecutorNotSelectedError`, and the
thread's ``last_executor`` is left as it was (the turn did not run there). Pinned by
``tests/test_executor_pool_local_gate.py::test_remote_selection_is_refused_without_a_request``.

``requires`` (D2): the candidate's static declaration is the default — no config key declares
one yet, so it is empty — and the trigger message may override it with a line
``REQUIRES: <cap>[, <cap> ...]`` (``REQUIRES: none`` = no requirement). See
:func:`requires_override`.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Iterable
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass, replace
from typing import Any

from ..config import ExecutorConfig, ExecutorPoolConfig
from .ledger import Ledger, build_ledger
from .report_http import observations_from_reports
from .select import (
    Candidate,
    Dispatch,
    Observation,
    Outcome,
    ProjectClones,
    role_may_run_remote,
    select_executor,
)
from .state import ExecutorStateStore, ThreadExecState, TimerPark, advance_timers

logger = logging.getLogger(__name__)

ReportSource = Callable[[float], list[Any]]
"""Reads the executors' dynamic report rows no older than the given seconds (Magickit's GET)."""

REQUIRES_NONE = "none"
_REQUIRES_PREFIX = "REQUIRES:"


class ExecutorNotSelectedError(RuntimeError):
    """The selector did not choose the local executor for this turn; nothing was touched."""

    def __init__(self, outcome: Outcome, park: TimerPark | None = None) -> None:
        self.outcome = outcome
        self.park = park
        kind = type(outcome).__name__
        detail = getattr(outcome, "detail", "")
        reason = getattr(outcome, "reason", None) or getattr(outcome, "code", None)
        suffix = f" (timer park {park.code})" if park is not None else ""
        super().__init__(f"executor not selected: {kind} {reason}: {detail}{suffix}")


def requires_override(body: str) -> frozenset[str] | None:
    """The handoff's ``requires`` override, or ``None`` when the message carries none (D2).

    A line that starts at column 0 with ``REQUIRES:`` overrides; the last such line wins.
    ``REQUIRES: none`` (or an empty list) is an explicit "no requirement". Capabilities are
    comma- or space-separated and lower-cased. Lines are split with :meth:`str.splitlines`, so a
    CRLF- or CR-terminated directive is read the same as an LF one. Pinned by
    ``tests/test_executor_pool_local_gate.py::test_requires_override_parsing`` and
    ``tests/test_executor_pool_local_gate.py::test_requires_override_parses_crlf_and_cr``.
    """
    lines = [ln for ln in body.splitlines() if ln.startswith(_REQUIRES_PREFIX)]
    if not lines:
        return None
    raw = lines[-1][len(_REQUIRES_PREFIX) :].strip().lower()
    caps = {c for c in re.split(r"[,\s]+", raw) if c}
    if caps == {REQUIRES_NONE}:
        return frozenset()
    caps.discard(REQUIRES_NONE)
    return frozenset(caps)


@dataclass(frozen=True)
class GateDecision:
    dispatch: Dispatch
    requires: frozenset[str]


class LocalExecutorGate:
    """Select the executor for one local dispatch, from the clone guard's same-tick result.

    State (``last_executor``, ``stranded_on``, the park timers) is read and written only for an
    explicit ledger: the implicit ledger has one executor and no timers, so it writes no file
    (INV-0). Pinned by ``tests/test_executor_pool_local_gate.py``.
    """

    def __init__(
        self,
        ledger: Ledger,
        *,
        pool: ExecutorPoolConfig,
        state_store: ExecutorStateStore | None,
        clock: Callable[[], float] = time.time,
        reports: ReportSource | None = None,
        want_version: str | None = None,
    ) -> None:
        if ledger.local is None:
            raise ValueError("the local dispatch path needs a transport='local' executor")
        self.ledger = ledger
        self._pool = pool
        self._store = state_store if not ledger.implicit else None
        self._clock = clock
        self._has_remote = any(e.transport == "remote" for e in ledger.executors)
        if self._has_remote and reports is None:
            raise ValueError("a ledger with remote executors needs a report source")
        self._reports = reports
        self._want_version = want_version

    @classmethod
    def from_settings(
        cls,
        executors: dict[str, ExecutorConfig],
        pool: ExecutorPoolConfig,
        *,
        hostname: str,
        sweep_projects: Iterable[str],
        state_store: ExecutorStateStore | None,
        reports: ReportSource | None = None,
        want_version: Callable[[], str | None] | None = None,
    ) -> LocalExecutorGate:
        """``reports`` / ``want_version`` are used only when the ledger has remote rows; neither
        is called otherwise (no Magickit read, no git — INV-0)."""
        ledger = build_ledger(executors, hostname=hostname, sweep_projects=sweep_projects)
        if not any(e.transport == "remote" for e in ledger.executors):
            return cls(ledger, pool=pool, state_store=state_store)
        return cls(
            ledger,
            pool=pool,
            state_store=state_store,
            reports=reports,
            want_version=want_version() if want_version is not None else None,
        )

    def observations(self, project: str, *, with_remote: bool = True) -> dict[str, Observation]:
        """The local observation, and — with remote rows and ``with_remote`` — the remote ones
        from the reports. ``with_remote=False`` reads no report (no Magickit call)."""
        local = self.ledger.local
        assert local is not None
        out = {local.name: self.local_observation(project)}
        if with_remote and self._has_remote and self._reports is not None:
            ttl = self._pool.liveness_ttl_s
            assert ttl is not None  # MindwireSettings requires it with [executors]
            remote = observations_from_reports(self._reports(ttl), self.ledger)
            remote.pop(local.name, None)
            out.update(remote)
        return out

    def local_observation(self, project: str) -> Observation:
        """The local executor as the clone guard saw it this tick: one slot, its clone clean.

        Built only after :meth:`~spirrow_mindwire.clone_guard.CloneGuard.check` returned, so the
        one clone is free and clean (a dirty clone already raised ``DirtyCloneError``, the
        unchanged exit-8 path).
        """
        local = self.ledger.local
        assert local is not None
        return Observation(
            name=local.name,
            observed_at=self._clock(),
            free_slots=1,
            clones={project: ProjectClones(slots_total=1, leased=0, free_clean=1, free_dirty=0)},
        )

    def select(self, *, thread_id: str, project: str, role: str, body: str) -> GateDecision:
        """:class:`GateDecision` when the local executor runs the turn, else raise.

        Raises :class:`ExecutorNotSelectedError` for every :class:`~.select.Wait` /
        :class:`~.select.Park`.
        """
        override = requires_override(body)
        requires = override if override is not None else frozenset()
        # A role that may not run remote (role_may_run_remote, the predicate select_executor's
        # filter 2 also uses) reads no report: an unreachable Magickit cannot slow local-only
        # work. Pinned by
        # tests/test_executor_pool_local_gate.py::test_local_only_role_still_runs_with_remote_rows.
        observations = self.observations(project, with_remote=role_may_run_remote(role))
        now = self._clock()
        # PR-A0: the lock spans the load and the save in _select_locked, so a conductor in flight
        # for another project cannot save between them (unit 5 runs several at once). The reports
        # above are read before it, so no network read runs while the lock is held.
        lock: AbstractContextManager[None] = (
            self._store.locked() if self._store is not None else nullcontext()
        )
        with lock:
            return self._select_locked(
                thread_id=thread_id,
                project=project,
                role=role,
                requires=requires,
                observations=observations,
                now=now,
            )

    def _select_locked(
        self,
        *,
        thread_id: str,
        project: str,
        role: str,
        requires: frozenset[str],
        observations: dict[str, Observation],
        now: float,
    ) -> GateDecision:
        threads = self._store.load() if self._store is not None else {}
        entry = threads.get(thread_id)
        candidate = Candidate(
            thread_id=thread_id,
            project=project,
            role=role,
            requires=requires,
            stranded_on=None if entry is None else entry.stranded_on,
            last_executor=None if entry is None else entry.last_executor,
        )
        outcome = select_executor(
            self.ledger,
            candidate,
            observations,
            now=now,
            liveness_ttl_s=self._pool.liveness_ttl_s,
            want_version=self._want_version,
            remote_enabled=self._has_remote and self._want_version is not None,
        )
        remote_pick = isinstance(outcome, Dispatch) and outcome.executor.transport == "remote"
        park: TimerPark | None = None
        if self._store is not None:
            nxt, park = advance_timers(
                entry or ThreadExecState(),
                outcome,
                now=now,
                offline_park_after_s=self._pool.offline_park_after_s,
                version_match_park_after_s=self._pool.version_match_park_after_s,
            )
            if remote_pick:
                # The turn does not run there in 4c-2, so it is not the thread's last executor.
                nxt = replace(nxt, last_executor=(entry or ThreadExecState()).last_executor)
            threads[thread_id] = nxt
            self._store.save(threads)
        if isinstance(outcome, Dispatch) and outcome.executor.transport == "local":
            return GateDecision(dispatch=outcome, requires=requires)
        if remote_pick:
            assert isinstance(outcome, Dispatch)
            logger.warning(
                "executor %s (remote) selected for %s/%s, but this build creates no remote "
                "request (unit 4c-2); the turn is not dispatched",
                outcome.executor.name,
                project,
                thread_id,
            )
        raise ExecutorNotSelectedError(outcome, park)
