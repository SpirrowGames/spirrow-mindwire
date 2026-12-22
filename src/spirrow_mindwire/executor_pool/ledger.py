"""The executor ledger as the selector sees it (ADR-2026-10-09-23 D1 / D2 / §7 (d)).

Two shapes reach :func:`spirrow_mindwire.executor_pool.select.select_executor`, and they travel
the same selection path (§7 (d): "D1 ... を、この選択を通らない別の選択経路で満たしてはならない"):

* the **explicit** ledger, built from ``[executors.<name>]`` by :func:`build_ledger`;
* the **implicit** ledger, built when ``[executors]`` is absent: the Conductor's own machine as
  the only executor, capabilities ``*``, slots 1, transport local, no wol.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Literal

from ..config import EXECUTOR_CAPABILITY_WILDCARD, ExecutorConfig

logger = logging.getLogger(__name__)

Transport = Literal["local", "remote"]


class LedgerError(ValueError):
    """An explicit ledger that must not be run: the Conductor stops at startup (design v1 §2)."""


@dataclass(frozen=True)
class Executor:
    """One executor of the ledger. ``projects is None`` means every project (implicit only)."""

    name: str
    transport: Transport
    capabilities: frozenset[str]
    slots: int
    projects: frozenset[str] | None
    wol: str | None = None

    def satisfies(self, requires: frozenset[str]) -> bool:
        """``requires ⊆ capabilities``; ``*`` satisfies anything (§7 (d))."""
        if EXECUTOR_CAPABILITY_WILDCARD in self.capabilities:
            return True
        return requires <= self.capabilities

    def serves(self, project: str) -> bool:
        return self.projects is None or project in self.projects


@dataclass(frozen=True)
class Ledger:
    executors: tuple[Executor, ...]
    implicit: bool

    def get(self, name: str) -> Executor | None:
        for e in self.executors:
            if e.name == name:
                return e
        return None

    @property
    def local(self) -> Executor | None:
        for e in self.executors:
            if e.transport == "local":
                return e
        return None


def implicit_ledger(hostname: str) -> Ledger:
    """The §7 (d) implicit ledger: this machine only, ``*``, slots 1, local, no wol."""
    return Ledger(
        executors=(
            Executor(
                name=hostname,
                transport="local",
                capabilities=frozenset({EXECUTOR_CAPABILITY_WILDCARD}),
                slots=1,
                projects=None,
                wol=None,
            ),
        ),
        implicit=True,
    )


def build_ledger(
    executors: Mapping[str, ExecutorConfig],
    *,
    hostname: str,
    sweep_projects: Iterable[str],
) -> Ledger:
    """The ledger the selector runs on, or :class:`LedgerError` for one that must not run.

    Empty ``executors`` yields :func:`implicit_ledger`. For an explicit ledger the three load
    checks of design v1 §2 apply (``*`` is already refused by :class:`ExecutorConfig`):

    (i) the ``transport = "local"`` executor, when present, is named after this machine;
    (ii) every sweep project is served by some executor — otherwise adding a ledger would leave a
         project that is silently never dispatched.

    A ``transport = "remote"`` row whose ``projects`` is not exactly one project is dropped with
    a warning before (ii) runs (msg-12452 §2: Magickit's one ``free_slots`` per executor cannot
    describe two projects' free capacity), so a project it alone served fails (ii). Pinned by
    ``tests/test_executor_pool_ledger.py::test_remote_row_with_two_projects_is_dropped``.

    Pinned by ``tests/test_executor_pool_ledger.py``.
    """
    if not executors:
        return implicit_ledger(hostname)
    rows: list[Executor] = []
    for name, cfg in executors.items():
        if cfg.transport == "local" and name.lower() != hostname.lower():
            raise LedgerError(
                f"[executors.{name}] is transport='local' but this machine is {hostname!r}: the "
                "local executor must be the Conductor's own machine"
            )
        if cfg.transport == "remote" and len(set(cfg.projects)) != 1:
            logger.warning(
                "[executors.%s] is transport='remote' with projects %s: a remote executor serves "
                "exactly one project (its report carries one free_slots); it is left out of the "
                "ledger",
                name,
                sorted(set(cfg.projects)),
            )
            continue
        rows.append(
            Executor(
                name=name,
                transport=cfg.transport,
                capabilities=frozenset(cfg.capabilities),
                slots=cfg.slots,
                projects=frozenset(cfg.projects),
                wol=cfg.wol,
            )
        )
    served = set().union(*(e.projects or frozenset() for e in rows))
    orphans = sorted(set(sweep_projects) - served)
    if orphans:
        raise LedgerError(
            f"sweep projects {orphans} are served by no [executors] row; they would never be "
            "dispatched"
        )
    return Ledger(executors=tuple(sorted(rows, key=lambda e: e.name)), implicit=False)
