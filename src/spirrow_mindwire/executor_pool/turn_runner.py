"""The executor's turn runner: one claimed request, one leased slot (ADR-2026-10-09-23 unit 4b-2).

The order is fixed by Bohr msg-10927 §2 (approved by Einstein, the go that followed it):

1. The tick's report is read only; its ``clean`` slots of the request's project are the
   *candidates*. ``dirty`` (``outside_pool`` / ``unresolvable`` included), ``absent`` and
   ``leased`` slots are never candidates, not even for recovery.
2. (The tick has already claimed the request and checked capacity.)
3. When ``stranded_on`` is this executor, the candidates narrow to slots where
   ``git rev-parse --verify -q <stranded_sha>^{commit}`` finds the commit; none left →
   ``git.stranded_commits`` with ``stranded_on`` in the reason, and no slot is leased. A probe
   that cannot complete (timeout, git not running, an unexpected exit) is
   ``git.branch_resolve_failed``, never "absent" (``tests/test_executor_turn_runner.py::
   test_object_probe_failure_parks_branch_resolve_failed``). The slot is then leased through
   the ordinary :class:`~..clone_slot_lease.LeaseStore`, restricted to the candidates.
4. With the lease held, the slot is classified again by
   :func:`~.executor_report.classify_slot` (containment, existence, clone guard). Only a slot
   that passes this re-check is written to (fetch, push, checkout); the report's verdict never
   is a permission. A slot that fails → the turn does not start and nothing is changed.
5. When the request carries ``stranded_sha``: ``git fetch --prune`` (a remote branch deleted since
   the last fetch must not survive as a stale tracking ref that "contains" the sha;
   ``tests/test_executor_turn_runner.py::test_deleted_remote_branch_does_not_clear``), then
   :mod:`.stranded` (refs only; one non-force push in the recovery case).
6. The turn itself goes to the injected :class:`TurnExecutor`, which runs the ordinary pre-turn
   (clone guard, git-sync pre-turn and its local-ahead check), the implementer and the post-turn.
7. The lease is returned in a ``finally``, whatever happened.

Clearing: a §7 (e) step that saw the remote contain ``stranded_sha`` sets
``git["stranded_cleared_sha"]`` to that sha. ``git["stranded_cleared"]`` is ``True`` only when the
turn itself returned no new stranded record; when it did (the turn's own post-turn push failed),
``stranded_cleared`` is ``False`` and the new ``stranded_*`` replace the old record
(``tests/test_executor_turn_runner.py::test_recovery_then_new_stranded_commit_does_not_clear``).

Nothing here stashes, resets, cleans or force-pushes; a dirty slot is left for a person or left
unused (msg-10927 §1). Pinned by ``tests/test_executor_turn_runner.py``.

This build has no production :class:`TurnExecutor`: ``mindwire executor-tick`` still refuses
request mode (exit 2) until the Magickit request adapter exists, so no request can reach a runner
outside the tests (Bohr msg-10925 §2).
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Collection
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol

from ..clone_guard import FALLBACK_DEFAULT_BRANCH
from ..clone_slot_lease import AcquireResult, LeaseError
from ..config import ExecutorLocalConfig
from ..git_sync import ProtectedBranchError, ThreadBranch
from ..git_sync.errors import GitParkCode
from ..git_sync.hook import GIT_NETWORK_TIMEOUT_S, GIT_TIMEOUT_S, GitRunner, GitSyncHook
from .executor_port import TurnRequest, TurnResult
from .executor_report import ExecutorReport, SlotCheck, classify_slot
from .stranded import GitProbeError, has_commit, pre_turn_stranded, probe_remote_branch

logger = logging.getLogger(__name__)


class SlotLeases(Protocol):
    """The slice of :class:`~..clone_slot_lease.LeaseStore` the runner uses."""

    def acquire(
        self,
        repo: str,
        slots_per_repo: int,
        *,
        thread_id: str,
        turn_id: str,
        now: datetime,
        allowed: Collection[str] | None = None,
    ) -> AcquireResult: ...

    def release(self, repo: str, slot: str, turn_id: str) -> None: ...


class TurnExecutor(Protocol):
    def execute(self, request: TurnRequest, slot: Path, branch: ThreadBranch | None) -> TurnResult:
        """Run the ordinary pre-turn, the turn and the post-turn in ``slot``."""


class _NoGitHub:
    """The runner only pushes through the hook; it never resolves a branch through GitHub."""

    async def list_prs_by_head(self, owner: str, repo: str, branch: str) -> list[Any]:
        raise RuntimeError("the executor turn runner does not resolve branches")

    async def aclose(self) -> None:
        return None


@dataclass
class SlotTurnRunner:
    config: ExecutorLocalConfig
    slots_root: Path
    slots_per_repo: int
    leases: SlotLeases
    check: SlotCheck
    git: GitRunner
    executor: TurnExecutor
    now: Callable[[], datetime]
    remote: str = "origin"

    def run(self, request: TurnRequest, report: ExecutorReport) -> TurnResult:
        repo = self.config.projects.get(request.project)
        if repo is None:  # the tick rejects this before claiming; guard the direct caller
            return self._fail(request, None, None, f"project {request.project!r} not served")
        candidates = [
            s.slot
            for p in report.projects
            if p.project == request.project
            for s in p.slots
            if s.state == "clean"
        ]
        sha, on = request.stranded_sha, request.stranded_on
        if sha is not None and on == self.config.name:
            try:
                candidates = [
                    c for c in candidates if has_commit(self.git, self.slots_root / repo / c, sha)
                ]
            except GitProbeError as exc:
                return self._park(request, None, GitParkCode.BRANCH_RESOLVE_FAILED, str(exc))
            if not candidates:
                return self._park(
                    request,
                    None,
                    GitParkCode.STRANDED_COMMITS,
                    f"no clean slot holds {sha}; stranded_on={on}",
                )
        if not candidates:
            return self._fail(request, None, None, "no clean slot for the request's project")
        acq = self.leases.acquire(
            repo,
            self.slots_per_repo,
            thread_id=request.thread_id,
            turn_id=request.request_id,
            now=self.now(),
            allowed=candidates,
        )
        if acq.lease is None:
            return self._fail(request, None, None, f"slot not leased: {acq.reason}")
        slot = acq.lease.slot
        try:
            return self._in_slot(request, repo, slot)
        finally:
            try:
                self.leases.release(repo, slot, request.request_id)
            except LeaseError as exc:
                logger.error("executor: lease %s/%s not returned: %s", repo, slot, exc)

    # -- inside the lease ----------------------------------------------------------------------

    def _in_slot(self, request: TurnRequest, repo: str, slot: str) -> TurnResult:
        path = self.slots_root / repo / slot
        again = classify_slot(slots_root=self.slots_root, repo=repo, path=path, check=self.check)
        if again.state != "clean":
            return self._fail(
                request, slot, "dirty", f"slot {slot} is {again.state}: {again.detail}"
            )
        branch: ThreadBranch | None = None
        if request.branch is not None:
            try:
                branch = ThreadBranch(
                    name=request.branch,
                    default_branch=self._default_branch(path),
                    overridden=request.branch_overridden,
                )
            except ProtectedBranchError as exc:
                return self._park(request, slot, GitParkCode.BRANCH_RESOLVE_FAILED, str(exc))
        cleared = pushed = False
        sha, on = request.stranded_sha, request.stranded_on
        if sha is not None and on is not None:
            if branch is None:
                return self._park(
                    request, slot, GitParkCode.BRANCH_RESOLVE_FAILED, "stranded_sha without branch"
                )
            fetch = self._try(path, ["fetch", "--prune", self.remote], GIT_NETWORK_TIMEOUT_S)
            if fetch is not None:
                return self._park(request, slot, GitParkCode.FETCH_FAILED, fetch)
            # ``--prune`` cannot be trusted for the target: it prunes only inside the configured
            # fetch refspec. Ask the remote, and refresh the tracking ref with an explicit refspec.
            try:
                present = probe_remote_branch(self.git, path, self.remote, branch.name)
            except GitProbeError as exc:
                return self._park(request, slot, GitParkCode.FETCH_FAILED, str(exc))
            if present:
                spec = f"+refs/heads/{branch.name}:refs/remotes/{self.remote}/{branch.name}"
                refresh = self._try(path, ["fetch", self.remote, spec], GIT_NETWORK_TIMEOUT_S)
                if refresh is not None:
                    return self._park(request, slot, GitParkCode.FETCH_FAILED, refresh)
            hook = GitSyncHook(path, remote=self.remote, github_factory=_NoGitHub, git=self.git)
            step = pre_turn_stranded(
                git=self.git,
                repo=path,
                remote=self.remote,
                branch=branch,
                sha=sha,
                stranded_on=on,
                executor=self.config.name,
                push=hook.push,
                remote_present=present,
            )
            if step.code is not None:
                return self._park(request, slot, step.code, step.summary)
            cleared, pushed = step.cleared, step.pushed
        result = self.executor.execute(request, path, branch)
        git = {**result.git, "slot": slot}
        if cleared:
            # The record cleared here is ``sha``. A turn that stranded a new commit returns its
            # own record, which must survive: then nothing is cleared, the new record replaces it.
            git["stranded_cleared"] = result.stranded_sha is None
            git["stranded_cleared_sha"] = sha
            git["stranded_pushed"] = pushed
        return TurnResult(
            request_id=result.request_id,
            ok=result.ok,
            body=result.body,
            git=git,
            stranded_sha=result.stranded_sha,
            stranded_on=result.stranded_on,
            error=result.error,
        )

    # -- helpers -------------------------------------------------------------------------------

    def _try(self, repo: Path, args: list[str], timeout: float) -> str | None:
        """``None`` on success, else what failed."""
        try:
            res = self.git(repo, args, timeout)
        except Exception as exc:  # subprocess.TimeoutExpired / OSError
            return f"git {' '.join(args)}: {type(exc).__name__}: {exc}"
        if res.returncode != 0:
            err = (res.stderr or res.stdout).strip().splitlines()
            return f"git {' '.join(args)}: exit {res.returncode}: {err[-1] if err else '-'}"
        return None

    def _default_branch(self, repo: Path) -> str:
        ref = f"refs/remotes/{self.remote}/HEAD"
        try:
            res = self.git(repo, ["symbolic-ref", "-q", ref], GIT_TIMEOUT_S)
        except Exception:
            return FALLBACK_DEFAULT_BRANCH
        out = res.stdout.strip()
        if res.returncode != 0 or not out:
            return FALLBACK_DEFAULT_BRANCH
        return out.removeprefix(f"refs/remotes/{self.remote}/")

    def _park(
        self, request: TurnRequest, slot: str | None, code: GitParkCode, summary: str
    ) -> TurnResult:
        """A pre-turn stop: the turn did not start. The stranded record, if any, is kept."""
        line = f"git.{code.value}: {request.thread_id} {request.branch or '-'} {summary}"
        return TurnResult(
            request_id=request.request_id,
            ok=False,
            body="",
            git={"code": f"git.{code.value}", "summary": summary, "slot": slot},
            stranded_sha=request.stranded_sha,
            stranded_on=request.stranded_on,
            error=line,
        )

    def _fail(
        self, request: TurnRequest, slot: str | None, code: str | None, detail: str
    ) -> TurnResult:
        return TurnResult(
            request_id=request.request_id,
            ok=False,
            body="",
            git={"code": code, "summary": detail, "slot": slot},
            stranded_sha=request.stranded_sha,
            stranded_on=request.stranded_on,
            error=detail,
        )


__all__ = ["SlotLeases", "SlotTurnRunner", "TurnExecutor"]
