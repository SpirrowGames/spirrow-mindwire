"""Choosing the executor for one candidate turn — a pure function (ADR-2026-10-09-23 D3, §7).

:func:`select_executor` filters the ledger (§7 (f): static ledger first, dynamic observations on
top) and ranks what is left (D3). It reads no clock, no file and no network: the caller passes
``now``, the ledger and the observations. For the implicit ledger the caller builds the one
local observation from the clone guard in the same tick, so selection makes no Magickit call
(§7 (d)).

The outcome is one of three:

* :class:`Dispatch` — run the turn on that executor;
* :class:`Wait` — nobody can take it this tick. ``reason`` says which wait it is, because the
  timers in :mod:`.state` treat them differently (``busy`` is an ordinary resource wait and never
  parks; ``no_version_match`` runs ``no_match_since``; ``offline`` / ``remote_disabled`` run
  ``offline_since``);
* :class:`Park` — a static fact that no tick will change (no executor in the ledger can ever
  satisfy the candidate).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

from .ledger import Executor, Ledger

IMPLEMENTER_ROLE = "implementer"


def role_may_run_remote(role: str) -> bool:
    """True when a turn of ``role`` may be dispatched to a remote executor.

    The one place this rule lives: :func:`select_executor` (filter 2) drops remote executors for
    any other role, and the local gate skips reading remote reports for it. Pinned by
    ``tests/test_executor_pool_select.py::test_role_may_run_remote_is_implementer_only``.
    """
    return role == IMPLEMENTER_ROLE


WaitReason = Literal["busy", "no_version_match", "offline", "remote_disabled"]
ParkCode = Literal["executor.no_capable", "executor.role_not_remote_capable"]


@dataclass(frozen=True)
class ProjectClones:
    """One project's slots on one executor (design v2 §4 — busy is not dirty)."""

    slots_total: int
    leased: int
    free_clean: int
    free_dirty: int

    @property
    def clone_dirty(self) -> bool:
        """Dirty only when no free slot is clean *and* some free slot is dirty. Every slot leased
        is busy, not dirty. Pinned by
        ``tests/test_executor_pool_select.py::test_all_slots_leased_is_busy_not_dirty``."""
        return self.free_clean == 0 and self.free_dirty > 0


@dataclass(frozen=True)
class Observation:
    """What one executor reported (remote: Magickit's dynamic report; local: the same tick)."""

    name: str
    observed_at: float
    free_slots: int
    clones: Mapping[str, ProjectClones]
    version: str | None = None
    sync_failed: bool = False
    reserved: bool = False


@dataclass(frozen=True)
class Candidate:
    thread_id: str
    project: str
    role: str
    requires: frozenset[str] = frozenset()
    stranded_on: str | None = None
    last_executor: str | None = None


@dataclass(frozen=True)
class Dispatch:
    executor: Executor
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Wait:
    reason: WaitReason
    detail: str
    wake: str | None = None
    """An executor with ``wol`` to wake (§7 (f)); not wired in unit 4 — WoL is out of scope."""
    versions_seen: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


@dataclass(frozen=True)
class Park:
    code: ParkCode
    detail: str
    notes: tuple[str, ...] = field(default=())


Outcome = Dispatch | Wait | Park


def select_executor(
    ledger: Ledger,
    candidate: Candidate,
    observations: Mapping[str, Observation],
    *,
    now: float,
    liveness_ttl_s: float | None,
    want_version: str | None,
    remote_enabled: bool,
) -> Outcome:
    """Filter and rank (§7 (a)(c)(e)(f), D3). Pinned by ``tests/test_executor_pool_select.py``.

    Order of the filters:

    1. ``stranded_on`` (explicit ledger only) narrows to that one executor — a must, not the D3
       preference (§7 (e)).
    2. A role other than implementer runs on the local executor only (design v1 §0).
    3. Static: ``requires ⊆ capabilities`` and the executor serves the project. Nothing left →
       :class:`Park` (no tick changes a static ledger).
    4. Remote executors drop out when ``remote_enabled`` is false (design v2 §2) — never to a
       local fallback: a candidate that only a remote can satisfy waits ``remote_disabled``.
    5. Liveness: local is always live; a remote one needs an observation no older than
       ``liveness_ttl_s`` (§7 (a): a stale "clean" is not trusted). None live → ``offline``.
    6. The live remote must report the project's clones (else excluded, with a note — §7 (f)),
       must not report a sync failure, and must report ``want_version`` (§7 (c)). None left
       → ``no_version_match``.
    7. Resource: no observation this tick (local included — there is no assumed free slot),
       reserved (D13), no free execution slot, ``clone_dirty`` (§7 (a)), or — when the project's
       clones are reported — no free clean clone (every clone leased) → excluded; none left →
       ``busy``. Pinned by
       ``tests/test_executor_pool_select.py::test_free_executor_slot_with_every_project_clone_leased_is_busy``
       and ``::test_local_without_observation_is_not_assumed_free``.
    8. Rank: the thread's previous executor, then most free slots (execution slots capped by
       free clean clones of the project), then name (D3).
    """
    notes: list[str] = []
    if not ledger.implicit:
        for name in sorted(observations):
            if ledger.get(name) is None:
                notes.append(f"report from {name!r} ignored: not in the [executors] ledger")

    pool = list(ledger.executors)
    if candidate.stranded_on is not None and not ledger.implicit:
        pool = [e for e in pool if e.name == candidate.stranded_on]
        if not pool:
            return Wait(
                reason="offline",
                detail=f"実行機オフライン: stranded_on={candidate.stranded_on} (not in ledger)",
                notes=tuple(notes),
            )

    capable = [e for e in pool if e.satisfies(candidate.requires) and e.serves(candidate.project)]
    if not role_may_run_remote(candidate.role):
        local_capable = [e for e in capable if e.transport == "local"]
        if not local_capable:
            code: ParkCode = (
                "executor.role_not_remote_capable" if capable else "executor.no_capable"
            )
            return Park(
                code=code,
                detail=(
                    f"role {candidate.role!r} runs on the local executor only, and none "
                    f"satisfies requires={sorted(candidate.requires)} for "
                    f"{candidate.project!r}"
                ),
                notes=tuple(notes),
            )
        capable = local_capable
    if not capable:
        return Park(
            code="executor.no_capable",
            detail=(
                f"no executor in the ledger serves {candidate.project!r} with "
                f"requires={sorted(candidate.requires)}"
            ),
            notes=tuple(notes),
        )

    enabled = [e for e in capable if e.transport == "local" or remote_enabled]
    if not enabled:
        return Wait(
            reason="remote_disabled",
            detail="remote 無効: Conductor にタグなし — only a remote executor can take this turn",
            notes=tuple(notes),
        )

    live: list[tuple[Executor, Observation | None]] = []
    for e in enabled:
        obs = observations.get(e.name)
        if e.transport == "local":
            live.append((e, obs))
            continue
        if obs is None or liveness_ttl_s is None or now - obs.observed_at > liveness_ttl_s:
            continue
        live.append((e, obs))
    if not live:
        wake = next((e.name for e in enabled if e.wol is not None), None)
        names = ", ".join(e.name for e in enabled)
        stranded = (
            f" stranded_on={candidate.stranded_on}" if candidate.stranded_on is not None else ""
        )
        return Wait(
            reason="offline",
            detail=f"実行機オフライン: {names}{stranded}",
            wake=wake,
            notes=tuple(notes),
        )

    matched: list[tuple[Executor, Observation | None]] = []
    versions: set[str] = set()
    for e, obs in live:
        if e.transport == "local":
            matched.append((e, obs))
            continue
        assert obs is not None
        if candidate.project not in obs.clones:
            notes.append(
                f"{e.name} x {candidate.project} excluded: the ledger lists the project but the "
                "report carries no clone for it"
            )
            continue
        if obs.sync_failed:
            notes.append(f"{e.name} excluded: its report carries a sync failure")
            continue
        if obs.version is not None:
            versions.add(obs.version)
        if want_version is not None and obs.version == want_version:
            matched.append((e, obs))
    if not matched:
        have = sorted(versions)
        return Wait(
            reason="no_version_match",
            detail=f"実行機バージョン不一致: 手元 {', '.join(have) or '-'} / 依頼 {want_version}",
            versions_seen=tuple(have),
            notes=tuple(notes),
        )

    ready: list[tuple[Executor, int]] = []
    for e, obs in matched:
        if obs is None:
            # One availability path only: a local executor needs an observation this tick too
            # (the caller builds it from the clone guard). Without one, nothing says it is free.
            notes.append(f"{e.name} excluded: no observation this tick")
            continue
        if obs.reserved or obs.free_slots <= 0:
            continue
        free = obs.free_slots
        clones = obs.clones.get(candidate.project)
        if clones is not None:
            # Executor capacity and project clone capacity are separate resources: a free
            # execution slot with every project clone leased is busy, not ready.
            if clones.clone_dirty:
                notes.append(f"{e.name} x {candidate.project} excluded: clone_dirty")
                continue
            if clones.free_clean <= 0:
                continue
            free = min(free, clones.free_clean)
        ready.append((e, free))
    if not ready:
        return Wait(
            reason="busy",
            detail="every matching executor is full, reserved, clone_dirty or unobserved",
            notes=tuple(notes),
        )

    def rank(item: tuple[Executor, int]) -> tuple[int, int, str]:
        e, free = item
        return (0 if e.name == candidate.last_executor else 1, -free, e.name)

    best, _ = min(ready, key=rank)
    return Dispatch(executor=best, notes=tuple(notes))
