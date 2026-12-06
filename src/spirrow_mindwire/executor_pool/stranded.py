"""Pre-turn handling of a stranded commit (ADR-2026-10-09-23 §7 (e); unit 4b-2, Bohr msg-10927 §2).

Runs on an executor, after ``git fetch``, in a slot the runner has leased and re-checked. It
reads refs and, in exactly one case, pushes once; it never touches the working tree — no
switch, no stash, no reset, no clean, no ``--force``. Pinned by
``tests/test_executor_turn_runner.py::test_no_stranded_path_changes_the_working_tree``.

* **Contains?** ``git rev-parse --verify -q <sha>^{commit}``: exit 1 is "no such commit here"
  (the usual answer on an executor that never made the commit); any other non-zero exit, a
  timeout or git not running is a failed probe, never "absent". Then
  ``git rev-parse --verify -q refs/remotes/<remote>/<branch>``: exit 1 (the branch is gone from
  the remote — the runner fetches with ``--prune``, so a deleted branch leaves no stale tracking
  ref) is "does not contain". Then
  ``git merge-base --is-ancestor <sha> refs/remotes/<remote>/<branch>``: 0 contains, 1 does not.
  Any other exit of any of the three, or git not running at all, is
  ``git.branch_resolve_failed``, returned and never raised. Pinned by
  ``tests/test_executor_turn_runner.py::test_contains_maps_exit_codes``,
  ``::test_object_probe_failure_parks_branch_resolve_failed`` and
  ``::test_deleted_remote_branch_does_not_clear``.
* Contains → the record may be cleared (``cleared``); the turn proceeds.
* **Another executor** (``stranded_on`` is not this one) and not contained →
  ``git.stranded_commits`` (safety net); the turn does not start.
* **This executor** and not contained → recovery: when the local thread branch's tip is
  ``stranded_sha`` and the remote branch exists and is its ancestor, push once through
  :class:`~..git_sync.ThreadBranch` (explicit refspec, no ``--force``). Push ok → ``cleared`` and
  ``pushed``; push refused → ``git.push_failed`` (the record stays). Tip not ``stranded_sha``, or
  the remote branch absent or not an ancestor → nothing can be pushed mechanically:
  ``git.local_ahead`` when the remote branch is absent or an ancestor of the local tip, else
  ``git.diverged``. Pinned by the ``test_own_*`` tests in that file.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..git_sync import ThreadBranch
from ..git_sync.errors import GitParkCode
from ..git_sync.hook import GIT_TIMEOUT_S, GitRunner


@dataclass(frozen=True)
class StrandedStep:
    """``code`` set: the turn does not start. ``cleared``: the remote branch contains the sha."""

    code: GitParkCode | None
    summary: str
    cleared: bool = False
    pushed: bool = False


class GitProbeError(Exception):
    """A git probe could not be completed (timeout, OS error, or an unexpected exit code)."""


def _rc(git: GitRunner, repo: Path, args: list[str]) -> tuple[int, str]:
    try:
        res = git(repo, args, GIT_TIMEOUT_S)
    except (subprocess.TimeoutExpired, OSError) as exc:
        raise GitProbeError(f"git {' '.join(args)}: {type(exc).__name__}: {exc}") from None
    return res.returncode, res.stdout.strip()


def has_commit(git: GitRunner, repo: Path, sha: str) -> bool:
    """Whether ``repo`` holds the commit ``sha``. Raises :class:`GitProbeError` when the probe
    itself fails — a failed probe is never read as "absent"."""
    args = ["rev-parse", "--verify", "-q", f"{sha}^{{commit}}"]
    rc, _ = _rc(git, repo, args)
    if rc == 0:
        return True
    if rc == 1:
        return False
    raise GitProbeError(f"git {' '.join(args)}: exit {rc}")


def remote_branch_exists(git: GitRunner, repo: Path, remote: str, branch: str) -> bool:
    """Whether ``refs/remotes/<remote>/<branch>`` exists. Raises :class:`GitProbeError`."""
    args = ["rev-parse", "--verify", "-q", f"refs/remotes/{remote}/{branch}"]
    rc, _ = _rc(git, repo, args)
    if rc == 0:
        return True
    if rc == 1:
        return False
    raise GitProbeError(f"git {' '.join(args)}: exit {rc}")


def contains(git: GitRunner, repo: Path, remote: str, branch: str, sha: str) -> bool:
    """Whether ``refs/remotes/<remote>/<branch>`` exists and contains ``sha``.

    Raises :class:`GitProbeError`."""
    if not has_commit(git, repo, sha):
        return False
    if not remote_branch_exists(git, repo, remote, branch):
        return False
    args = ["merge-base", "--is-ancestor", sha, f"refs/remotes/{remote}/{branch}"]
    rc, _ = _rc(git, repo, args)
    if rc == 0:
        return True
    if rc == 1:
        return False
    raise GitProbeError(f"git {' '.join(args)}: exit {rc}")


def pre_turn_stranded(
    *,
    git: GitRunner,
    repo: Path,
    remote: str,
    branch: ThreadBranch,
    sha: str,
    stranded_on: str,
    executor: str,
    push: Callable[[ThreadBranch], None],
) -> StrandedStep:
    """Decide the §7 (e) step for one leased slot. Never raises for a git outcome."""
    b = branch.name
    try:
        if contains(git, repo, remote, b, sha):
            return StrandedStep(None, f"{remote}/{b} contains {sha}", cleared=True)
    except GitProbeError as exc:
        return StrandedStep(GitParkCode.BRANCH_RESOLVE_FAILED, str(exc))
    if stranded_on != executor:
        return StrandedStep(
            GitParkCode.STRANDED_COMMITS,
            f"{remote}/{b} does not contain {sha}; stranded_on={stranded_on}",
        )
    try:
        return _recover_own(git, repo, remote, branch, sha, push)
    except GitProbeError as exc:
        return StrandedStep(GitParkCode.BRANCH_RESOLVE_FAILED, str(exc))


def _recover_own(
    git: GitRunner,
    repo: Path,
    remote: str,
    branch: ThreadBranch,
    sha: str,
    push: Callable[[ThreadBranch], None],
) -> StrandedStep:
    b = branch.name
    local_ref, remote_ref = f"refs/heads/{b}", f"refs/remotes/{remote}/{b}"
    rc, tip = _rc(git, repo, ["rev-parse", "--verify", "-q", local_ref])
    if rc not in (0, 1):
        raise GitProbeError(f"git rev-parse {local_ref}: exit {rc}")
    rc_remote, _ = _rc(git, repo, ["rev-parse", "--verify", "-q", remote_ref])
    if rc_remote not in (0, 1):
        raise GitProbeError(f"git rev-parse {remote_ref}: exit {rc_remote}")
    remote_exists = rc_remote == 0
    if rc == 0 and tip == sha and remote_exists:
        rc_anc, _ = _rc(git, repo, ["merge-base", "--is-ancestor", remote_ref, sha])
        if rc_anc == 0:
            try:
                push(branch)
            except Exception as exc:  # the hook's push raises its own git-failure type
                return StrandedStep(GitParkCode.PUSH_FAILED, f"pre-turn push of {sha}: {exc}")
            return StrandedStep(None, f"pushed {sha} to {remote}/{b}", cleared=True, pushed=True)
        if rc_anc != 1:
            raise GitProbeError(f"git merge-base --is-ancestor {remote_ref} {sha}: exit {rc_anc}")
        return StrandedStep(GitParkCode.DIVERGED, f"{remote_ref} is not an ancestor of {sha}")
    # Nothing can be pushed mechanically: say how local and remote stand, as before (§7 (e)).
    why = f"local {b} tip is {tip or '(absent)'}, stranded_sha is {sha}"
    if not remote_exists:
        return StrandedStep(GitParkCode.LOCAL_AHEAD, f"{why}; {remote_ref} is absent")
    if rc != 0:
        return StrandedStep(GitParkCode.LOCAL_AHEAD, why)
    rc_anc, _ = _rc(git, repo, ["merge-base", "--is-ancestor", remote_ref, local_ref])
    if rc_anc == 0:
        return StrandedStep(GitParkCode.LOCAL_AHEAD, why)
    if rc_anc == 1:
        return StrandedStep(GitParkCode.DIVERGED, f"{why}; local and {remote_ref} diverged")
    raise GitProbeError(f"git merge-base --is-ancestor {remote_ref} {local_ref}: exit {rc_anc}")


__all__ = [
    "GitProbeError",
    "StrandedStep",
    "contains",
    "has_commit",
    "pre_turn_stranded",
    "remote_branch_exists",
]
