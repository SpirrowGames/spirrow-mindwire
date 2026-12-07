"""The executor's dynamic report — built from scratch every tick (ADR-2026-10-09-23 §2.2, §7 (a)).

The executor inspects every slot of every project in its ``[executor_local]`` config with the
same check the clone guard applies before a dispatch, and the result is sent to Magickit as the
*whole* report, overwriting the previous one. Nothing here remembers an earlier tick: a slot an
operator cleaned by hand reads clean on the very next tick, which is what lets a dirty clone
return to the candidates (§7 (a)). Nothing here cleans a slot either — the inspection only reads.

Only the dynamic facts are reported: alive (the report's timestamp), the running version, the
free execution slots, per-project slot counts and the sync failure. ``capabilities`` / ``slots`` /
``wol`` belong to the Conductor's ledger and are deliberately absent (§2.2: "台帳と報告に同じ
情報を二重に持たない").
"""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from ..clone_slot import slot_dirs
from .select import ProjectClones

SlotState = Literal["leased", "clean", "dirty", "absent"]

OUTSIDE_POOL = "outside_pool"
UNRESOLVABLE = "unresolvable"
"""Detail of a slot whose real path is not ``<slots_root>/<repo>/<slot>`` (a link elsewhere)."""

SlotCheck = Callable[[Path], "str | None"]
"""Clone-guard check of one slot: ``None`` when clean, else the reason it is not."""


@dataclass(frozen=True)
class SlotReport:
    slot: str
    state: SlotState
    detail: str | None = None


@dataclass(frozen=True)
class ProjectReport:
    """One project's slots on this executor, with the per-slot breakdown (design v2 §4)."""

    project: str
    repo: str
    slots: tuple[SlotReport, ...]

    @property
    def slots_total(self) -> int:
        return len(self.slots)

    @property
    def leased(self) -> int:
        return sum(1 for s in self.slots if s.state == "leased")

    @property
    def free_clean(self) -> int:
        # An absent slot is provisioned from the bare mirror when it is borrowed (clone_slot
        # A1), so it is as available as a clean one; a provisioning failure parks that turn.
        return sum(1 for s in self.slots if s.state in ("clean", "absent"))

    @property
    def free_dirty(self) -> int:
        return sum(1 for s in self.slots if s.state == "dirty")

    def as_clones(self) -> ProjectClones:
        return ProjectClones(
            slots_total=self.slots_total,
            leased=self.leased,
            free_clean=self.free_clean,
            free_dirty=self.free_dirty,
        )

    def to_json(self) -> dict[str, Any]:
        clones = self.as_clones()
        return {
            "project": self.project,
            "slots_total": clones.slots_total,
            "leased": clones.leased,
            "free_clean": clones.free_clean,
            "free_dirty": clones.free_dirty,
            "clone_dirty": clones.clone_dirty,
            "slots": [{"slot": s.slot, "state": s.state, "detail": s.detail} for s in self.slots],
        }


@dataclass(frozen=True)
class ExecutorReport:
    """The whole dynamic report for one tick. ``to_json`` is what replaces the previous one."""

    name: str
    observed_at: float
    version: str | None
    free_slots: int
    projects: tuple[ProjectReport, ...]
    sync_failed: bool = False
    sync_detail: str | None = None

    def to_json(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "observed_at": self.observed_at,
            "version": self.version,
            "free_slots": self.free_slots,
            "sync_failed": self.sync_failed,
            "sync_detail": self.sync_detail,
            "projects": [p.to_json() for p in self.projects],
        }


def _resolve(path: Path) -> Path | None:
    """``path.resolve()``, or ``None`` when resolution raises (a symlink loop and the like)."""
    try:
        return path.resolve()
    except (OSError, RuntimeError):
        return None


def inspect_project(
    *,
    slots_root: Path,
    project: str,
    repo: str,
    slots_per_repo: int,
    leased_slots: Collection[str],
    check: SlotCheck,
) -> ProjectReport:
    """Classify every slot of ``repo``: leased (busy), absent, clean or dirty.

    A leased slot is not inspected — a turn is working in it, and busy is not dirty (design v2
    §4). Pinned by ``tests/test_executor_tick.py::test_report_counts_leased_absent_clean_dirty``.

    Before anything else touches a slot path, its real location is checked: a slot (or the repo
    directory above it) that is a symlink / junction resolving anywhere other than
    ``<slots_root>/<repo>/<slot>`` is reported ``dirty`` with detail ``outside_pool`` and is
    neither tested for existence nor inspected, so a link to a person's working clone is never
    read. A dirty slot is never a candidate. Pinned by
    ``tests/test_executor_tick.py::test_slot_symlink_outside_pool_is_not_inspected`` and
    ``tests/test_executor_tick.py::test_repo_dir_symlink_outside_pool_is_not_inspected``.

    A slot whose real location cannot be worked out — resolution raises (a symlink loop raises
    ``RuntimeError`` or ``OSError`` depending on the Python version), or a link exists but leads
    nowhere — is reported ``dirty`` with detail ``unresolvable`` for that slot alone; the other
    slots and projects are still reported. Pinned by
    ``tests/test_executor_tick.py::test_unresolvable_slot_is_dirty_and_others_still_reported``
    and ``tests/test_executor_tick.py::test_cyclic_slot_symlink_is_dirty_and_others_reported``.
    """
    reports: list[SlotReport] = []
    for path in slot_dirs(slots_root, repo, slots_per_repo):
        if path.name in leased_slots:
            reports.append(SlotReport(path.name, "leased"))
            continue
        reports.append(classify_slot(slots_root=slots_root, repo=repo, path=path, check=check))
    return ProjectReport(project=project, repo=repo, slots=tuple(reports))


def classify_slot(*, slots_root: Path, repo: str, path: Path, check: SlotCheck) -> SlotReport:
    """One unleased slot: containment first, then existence, then the clone-guard check.

    Shared by the report (:func:`inspect_project`) and by the turn runner's re-check after it
    has taken the lease (unit 4b-2, Bohr msg-10927 §2 step 4), so both apply the same rule.
    """
    pool = _resolve(slots_root)
    real = _resolve(path)
    if pool is None or real is None:
        return SlotReport(path.name, "dirty", UNRESOLVABLE)
    if real != pool / repo / path.name:
        return SlotReport(path.name, "dirty", OUTSIDE_POOL)
    if not path.exists():
        # A link that is there but leads nowhere (dangling, or a loop the platform resolves
        # without raising) is not an empty slot a clone may be created in.
        if os.path.lexists(path):
            return SlotReport(path.name, "dirty", UNRESOLVABLE)
        return SlotReport(path.name, "absent")
    reason = check(path)
    if reason is None:
        return SlotReport(path.name, "clean")
    return SlotReport(path.name, "dirty", reason)


def build_report(
    *,
    name: str,
    now: float,
    version: str | None,
    slots_root: Path,
    projects: Mapping[str, str],
    slots_per_repo: int,
    leased: Mapping[str, Collection[str]],
    check: SlotCheck,
    sync_failed: bool,
    sync_detail: str | None,
) -> ExecutorReport:
    """Inspect every configured project and assemble the full report.

    ``free_slots`` is 1 when no slot of any project is leased and 0 otherwise: phase 1 runs one
    turn at a time per executor (ADR-2026-10-09-23 §4, "フェーズ 1 では並列化しない"); unit 5
    revisits it. Pinned by
    ``tests/test_executor_tick.py::test_free_slots_zero_while_any_slot_leased``.
    """
    reports = tuple(
        inspect_project(
            slots_root=slots_root,
            project=project,
            repo=repo,
            slots_per_repo=slots_per_repo,
            leased_slots=leased.get(repo, ()),
            check=check,
        )
        for project, repo in sorted(projects.items())
    )
    busy = any(p.leased for p in reports)
    return ExecutorReport(
        name=name,
        observed_at=now,
        version=version,
        free_slots=0 if busy else 1,
        projects=reports,
        sync_failed=sync_failed,
        sync_detail=sync_detail,
    )
