"""The executor selector on the Conductor's local dispatch path (ADR-23 §7 (d), unit 4a-2).

:class:`LocalExecutorGate` is what :class:`~spirrow_mindwire.dispatcher.core.Dispatcher` asks,
right after the clone guard passed and before anything else touches the clone, whether this turn
runs here. It builds the one local :class:`~.select.Observation` from that guard result (same
tick, no Magickit call — §7 (d)) and runs :func:`~.select.select_executor` on the ledger. With no
``[executors]`` the ledger is the implicit one (this machine, ``*``, slots 1, local), so the
answer is always :class:`~.select.Dispatch` and the turn runs exactly as before (INV-0).

Any other outcome raises :class:`ExecutorNotSelectedError` before the pin write, so the clone is
left as found. In 4a a remote row is refused at load (Obj-1-6), so only an explicit, local-only
ledger can produce one (e.g. a ``REQUIRES:`` line the local row does not satisfy). Turning that
into a park reason / a remote turn request is 4c's (D5); until then it fails loudly.

``requires`` (D2): the candidate's static declaration is the default — no config key declares
one yet, so it is empty — and the trigger message may override it with a line
``REQUIRES: <cap>[, <cap> ...]`` (``REQUIRES: none`` = no requirement). See
:func:`requires_override`.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from ..config import ExecutorConfig, ExecutorPoolConfig
from .ledger import Ledger, build_ledger
from .select import Candidate, Dispatch, Observation, Outcome, ProjectClones, select_executor
from .state import ExecutorStateStore, ThreadExecState, TimerPark, advance_timers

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
    ) -> None:
        if ledger.local is None:
            raise ValueError("the local dispatch path needs a transport='local' executor")
        self.ledger = ledger
        self._pool = pool
        self._store = state_store if not ledger.implicit else None
        self._clock = clock

    @classmethod
    def from_settings(
        cls,
        executors: dict[str, ExecutorConfig],
        pool: ExecutorPoolConfig,
        *,
        hostname: str,
        sweep_projects: Iterable[str],
        state_store: ExecutorStateStore | None,
    ) -> LocalExecutorGate:
        ledger = build_ledger(executors, hostname=hostname, sweep_projects=sweep_projects)
        return cls(ledger, pool=pool, state_store=state_store)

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
        local = self.ledger.local
        assert local is not None
        now = self._clock()
        outcome = select_executor(
            self.ledger,
            candidate,
            {local.name: self.local_observation(project)},
            now=now,
            liveness_ttl_s=self._pool.liveness_ttl_s,
            want_version=None,
            remote_enabled=False,
        )
        park: TimerPark | None = None
        if self._store is not None:
            nxt, park = advance_timers(
                entry or ThreadExecState(),
                outcome,
                now=now,
                offline_park_after_s=self._pool.offline_park_after_s,
                version_match_park_after_s=self._pool.version_match_park_after_s,
            )
            threads[thread_id] = nxt
            self._store.save(threads)
        if isinstance(outcome, Dispatch) and outcome.executor.transport == "local":
            return GateDecision(dispatch=outcome, requires=requires)
        raise ExecutorNotSelectedError(outcome, park)
