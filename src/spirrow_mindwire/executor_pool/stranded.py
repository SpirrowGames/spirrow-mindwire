"""Pre-turn handling of a stranded commit (ADR-2026-10-09-23 §7 (e); unit 4b-2, Bohr msg-10927 §2).

Runs on an executor, after ``git fetch``, in a slot the runner has leased and re-checked. It
reads refs and, in exactly one case, pushes once; it never touches the working tree — no
switch, no stash, no reset, no clean, no ``--force``. Pinned by
``tests/test_executor_turn_runner.py::test_no_stranded_path_changes_the_working_tree``.

* **Contains?** ``git rev-parse --verify -q <sha>^{commit}``: exit 1 is "no such commit here"
  (the usual answer on an executor that never made the commit); any other non-zero exit, a
  timeout or git not running is a failed probe, never "absent". Then
  whether the remote has the branch *now*: :func:`probe_remote_branch` asks the remote itself
  (``git ls-remote``), not the tracking ref, because a configured fetch refspec that does not
  cover the branch leaves a stale tracking ref behind even under ``fetch --prune``. Absent on the
  remote → "does not contain", whatever the tracking ref says. Present → the runner has just
  refreshed ``refs/remotes/<remote>/<branch>`` with an explicit refspec, so that ref is current;
  then ``git merge-base --is-ancestor <sha> refs/remotes/<remote>/<branch>``: 0 contains, 1 does
  not. Pinned by
  ``tests/test_executor_turn_runner.py::test_deleted_branch_outside_fetch_refspec_does_not_clear``.
  Any other exit of any of these, or git not running at all, is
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
  ``git.local_ahead`` when the remote has no such branch or it is an ancestor of the local tip, else
  ``git.diverged``. Pinned by the ``test_own_*`` tests in that file.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from ..git_sync import ThreadBranch
from ..git_sync.errors import GitParkCode
from ..git_sync.hook import GIT_NETWORK_TIMEOUT_S, GIT_TIMEOUT_S, GitRunner


@dataclass(frozen=True)
class StrandedStep:
    """``code`` set: the turn does not start. ``cleared``: the remote branch contains the sha."""

    code: GitParkCode | None
    summary: str
    cleared: bool = False
    pushed: bool = False


class GitProbeError(Exception):
    """A git probe could not be completed (timeout, OS error, or an unexpected exit code)."""


def _rc(
    git: GitRunner, repo: Path, args: list[str], timeout: float = GIT_TIMEOUT_S
) -> tuple[int, str]:
    try:
        res = git(repo, args, timeout)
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


def probe_remote_branch(git: GitRunner, repo: Path, remote: str, branch: str) -> bool:
    """Whether the remote itself has ``refs/heads/<branch>`` right now (``git ls-remote``).

    The tracking ref cannot answer this: ``fetch --prune`` only prunes refs inside the configured
    fetch refspec, so a narrowed refspec keeps a deleted branch's tracking ref. Exit 0 with the
    exact ref listed → present; exit 2 (no match) or exit 0 without the exact ref (``ls-remote``
    patterns match by tail) → absent; anything else, a timeout or git not running → raises
    :class:`GitProbeError`."""
    ref = f"refs/heads/{branch}"
    args = ["ls-remote", "--exit-code", remote, ref]
    rc, out = _rc(git, repo, args, GIT_NETWORK_TIMEOUT_S)
    if rc == 2:
        return False
    if rc != 0:
        raise GitProbeError(f"git {' '.join(args)}: exit {rc}")
    return any(line.split("\t", 1)[-1].strip() == ref for line in out.splitlines())


def contains(
    git: GitRunner, repo: Path, remote: str, branch: str, sha: str, *, remote_present: bool
) -> bool:
    """Whether the remote branch exists and contains ``sha``.

    ``remote_present`` is :func:`probe_remote_branch`'s answer; when it is true the caller has
    refreshed ``refs/remotes/<remote>/<branch>`` from the remote, and a missing tracking ref is a
    failed probe. Raises :class:`GitProbeError`."""
    if not has_commit(git, repo, sha):
        return False
    if not remote_present:
        return False
    if not remote_branch_exists(git, repo, remote, branch):
        raise GitProbeError(f"refs/remotes/{remote}/{branch} missing after refresh")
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
    remote_present: bool,
) -> StrandedStep:
    """Decide the §7 (e) step for one leased slot. Never raises for a git outcome.

    ``remote_present``: :func:`probe_remote_branch`'s answer, with the tracking ref refreshed."""
    b = branch.name
    try:
        if contains(git, repo, remote, b, sha, remote_present=remote_present):
            return StrandedStep(None, f"{remote}/{b} contains {sha}", cleared=True)
    except GitProbeError as exc:
        return StrandedStep(GitParkCode.BRANCH_RESOLVE_FAILED, str(exc))
    if stranded_on != executor:
        return StrandedStep(
            GitParkCode.STRANDED_COMMITS,
            f"{remote}/{b} does not contain {sha}; stranded_on={stranded_on}",
        )
    try:
        return _recover_own(git, repo, remote, branch, sha, push, remote_present)
    except GitProbeError as exc:
        return StrandedStep(GitParkCode.BRANCH_RESOLVE_FAILED, str(exc))


def _recover_own(
    git: GitRunner,
    repo: Path,
    remote: str,
    branch: ThreadBranch,
    sha: str,
    push: Callable[[ThreadBranch], None],
    remote_present: bool,
) -> StrandedStep:
    b = branch.name
    local_ref, remote_ref = f"refs/heads/{b}", f"refs/remotes/{remote}/{b}"
    rc, tip = _rc(git, repo, ["rev-parse", "--verify", "-q", local_ref])
    if rc not in (0, 1):
        raise GitProbeError(f"git rev-parse {local_ref}: exit {rc}")
    # Existence is the remote's answer, never the (possibly stale) tracking ref's.
    remote_exists = remote_present
    if remote_exists and not remote_branch_exists(git, repo, remote, b):
        raise GitProbeError(f"{remote_ref} missing after refresh")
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
    "probe_remote_branch",
    "remote_branch_exists",
]
