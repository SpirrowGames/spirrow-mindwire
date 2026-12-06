"""SlotTurnRunner and the §7 (e) stranded-commit step (ADR-2026-10-09-23 unit 4b-2).

Real temporary git repos for the git side; the turn itself is a fake :class:`TurnExecutor`.
The order under test is Bohr msg-10927 §2.
"""

from __future__ import annotations

import subprocess
from collections.abc import Collection, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import pytest

from spirrow_mindwire.clone_guard import GitResult
from spirrow_mindwire.clone_slot_lease import AcquireResult, LeaseStore
from spirrow_mindwire.config import ExecutorLocalConfig
from spirrow_mindwire.executor_pool.executor_port import TurnRequest, TurnResult
from spirrow_mindwire.executor_pool.executor_report import (
    ExecutorReport,
    ProjectReport,
    SlotCheck,
    SlotReport,
    build_report,
)
from spirrow_mindwire.executor_pool.stranded import (
    GitProbeError,
    contains,
    has_commit,
    probe_remote_branch,
)
from spirrow_mindwire.executor_pool.turn_runner import SlotLeases, SlotTurnRunner
from spirrow_mindwire.git_sync import ThreadBranch
from spirrow_mindwire.git_sync.hook import GitRunner, _subprocess_git

NAME = "sg-proof-dev-01"
PROJECT = "spirrow-playproof"
BRANCH = "loop/t-x"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@e", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _commit(repo: Path, name: str) -> str:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return _git(repo, "rev-parse", "HEAD")


@dataclass
class Env:
    origin: Path
    root: Path
    slot: Path
    state: Path


@pytest.fixture
def env(tmp_path: Path) -> Env:
    seed = tmp_path / "seed"
    seed.mkdir()
    _git(seed, "init", "-q", "-b", "main")
    _commit(seed, "a")
    origin = tmp_path / "origin.git"
    _git(tmp_path, "clone", "-q", "--bare", str(seed), str(origin))
    root = tmp_path / "slots"
    slot = root / PROJECT / "slot-01"
    slot.parent.mkdir(parents=True)
    _git(tmp_path, "clone", "-q", str(origin), str(slot))
    state = tmp_path / "state"
    state.mkdir()
    return Env(origin, root, slot, state)


def _strand(env: Env) -> str:
    """Thread branch pushed at main, then one local commit that is not pushed; back on main."""
    _git(env.slot, "switch", "-q", "-c", BRANCH)
    _git(env.slot, "push", "-q", "origin", f"refs/heads/{BRANCH}:refs/heads/{BRANCH}")
    sha = _commit(env.slot, "b")
    _git(env.slot, "switch", "-q", "main")
    return sha


def _snapshot(repo: Path) -> tuple[str, str, str, str]:
    return (
        _git(repo, "status", "--porcelain=v1", "--untracked-files=all"),
        _git(repo, "rev-parse", "HEAD"),
        _git(repo, "symbolic-ref", "-q", "HEAD"),
        _git(repo, "stash", "list"),
    )


def _remote_has(env: Env, sha: str) -> bool:
    res = subprocess.run(
        ["git", "merge-base", "--is-ancestor", sha, f"refs/heads/{BRANCH}"],
        cwd=env.origin,
        capture_output=True,
    )
    return res.returncode == 0


@dataclass
class FakeExecutor:
    calls: list[tuple[str, Path, str | None]] = field(default_factory=list)
    raises: bool = False
    strands: str | None = None  # the turn's own post-turn push failed with this commit

    def execute(self, request: TurnRequest, slot: Path, branch: ThreadBranch | None) -> TurnResult:
        self.calls.append((request.request_id, slot, None if branch is None else branch.name))
        if self.raises:
            raise RuntimeError("turn boom")
        return TurnResult(
            request_id=request.request_id,
            ok=True,
            body="done",
            git={"pushed": 0},
            stranded_sha=self.strands,
            stranded_on=None if self.strands is None else NAME,
        )


def _clean_check(path: Path) -> str | None:
    return "dirty_tree" if (path / "dirt").exists() else None


def _req(sha: str | None = None, on: str | None = None, branch: str | None = BRANCH) -> TurnRequest:
    return TurnRequest(
        request_id="r1",
        thread_id="T-x",
        project=PROJECT,
        role="implementer",
        tag="executor/v1.0.0",
        handoff_msg_id="msg-1",
        branch=branch,
        stranded_sha=sha,
        stranded_on=on,
    )


def _report(env: Env, check: SlotCheck = _clean_check) -> ExecutorReport:
    return build_report(
        name=NAME,
        now=1.0,
        version="executor/v1.0.0",
        slots_root=env.root,
        projects={PROJECT: PROJECT},
        slots_per_repo=1,
        leased={},
        check=check,
        sync_failed=False,
        sync_detail=None,
    )


def _git_failing(match: str, rc: int = 1) -> GitRunner:
    def runner(repo: Path, args: Sequence[str], timeout: float) -> GitResult:
        if args and args[0] == match:
            return GitResult(rc, "", f"{match} refused (test)")
        return _subprocess_git(repo, args, timeout)

    return runner


def _runner(
    env: Env,
    executor: FakeExecutor,
    *,
    git: GitRunner = _subprocess_git,
    check: SlotCheck = _clean_check,
    leases: SlotLeases | None = None,
) -> SlotTurnRunner:
    return SlotTurnRunner(
        config=ExecutorLocalConfig(name=NAME, projects={PROJECT: PROJECT}),
        slots_root=env.root,
        slots_per_repo=1,
        leases=leases or LeaseStore(env.state),
        check=check,
        git=git,
        executor=executor,
        now=lambda: datetime(2026, 12, 6, tzinfo=UTC),
    )


def _lease_free(env: Env) -> bool:
    return LeaseStore(env.state).leases(PROJECT) == []


# -- ordinary turn ---------------------------------------------------------------------------------


def test_clean_slot_runs_the_turn_and_returns_the_lease(env: Env) -> None:
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(), _report(env))
    assert res.ok and res.body == "done" and res.git["slot"] == "slot-01"
    assert ex.calls == [("r1", env.slot, BRANCH)]
    assert "stranded_cleared" not in res.git
    assert _lease_free(env)


def test_executor_that_raises_still_returns_the_lease(env: Env) -> None:
    with pytest.raises(RuntimeError):
        _runner(env, FakeExecutor(raises=True)).run(_req(), _report(env))
    assert _lease_free(env)


# -- step 3 / 4: candidates and the re-check under the lease ---------------------------------------


def test_slot_dirty_on_recheck_does_not_start_and_changes_nothing(env: Env) -> None:
    report = _report(env)  # clean at report time
    (env.slot / "dirt").write_text("x", encoding="utf-8")  # dirtied before the lease
    before = _snapshot(env.slot)
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(), report)
    assert not res.ok and res.git["code"] == "dirty" and "dirty_tree" in (res.error or "")
    assert ex.calls == [] and _snapshot(env.slot) == before and _lease_free(env)


@dataclass
class SpyLeases:
    acquired: list[Collection[str] | None] = field(default_factory=list)

    def acquire(
        self,
        repo: str,
        slots_per_repo: int,
        *,
        thread_id: str,
        turn_id: str,
        now: datetime,
        allowed: Collection[str] | None = None,
    ) -> AcquireResult:
        self.acquired.append(allowed)
        return AcquireResult(None, "no_free_slot")

    def release(
        self, repo: str, slot: str, turn_id: str
    ) -> None:  # pragma: no cover - never leased
        raise AssertionError("nothing was leased")


@pytest.mark.parametrize("detail", ["outside_pool", "unresolvable"])
def test_outside_pool_or_unresolvable_slot_is_never_selected(env: Env, detail: str) -> None:
    sha = _strand(env)
    report = ExecutorReport(
        name=NAME,
        observed_at=1.0,
        version="executor/v1.0.0",
        free_slots=1,
        projects=(ProjectReport(PROJECT, PROJECT, (SlotReport("slot-01", "dirty", detail),)),),
    )
    spy, ex = SpyLeases(), FakeExecutor()
    for req in (_req(), _req(sha=sha, on=NAME)):
        res = _runner(env, ex, leases=spy).run(req, report)
        assert not res.ok
    assert spy.acquired == [] and ex.calls == []


def test_acquire_lends_only_an_allowed_slot(tmp_path: Path) -> None:
    store = LeaseStore(tmp_path)
    now = datetime(2026, 12, 6, tzinfo=UTC)
    got = store.acquire("r", 3, thread_id="T", turn_id="t1", now=now, allowed=["slot-02"])
    assert got.lease is not None and got.lease.slot == "slot-02"
    none = store.acquire("r", 3, thread_id="U", turn_id="t2", now=now, allowed=["slot-02"])
    assert none.lease is None and none.reason == "no_free_slot"
    assert "U" not in store._read()["repos"]["r"]["waiting"]  # no wait recorded


# -- §7 (e) on stranded_on: recovery ---------------------------------------------------------------


def test_own_recovery_pushes_once_and_runs_the_turn(env: Env) -> None:
    sha = _strand(env)
    before = _snapshot(env.slot)
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(sha=sha, on=NAME), _report(env))
    assert res.ok and ex.calls
    assert res.git["stranded_cleared"] is True and res.git["stranded_pushed"] is True
    assert _remote_has(env, sha)
    assert _snapshot(env.slot) == before  # refs only; the working tree is untouched
    assert _lease_free(env)


def test_own_recovery_push_failure_parks_push_failed_and_keeps_the_record(env: Env) -> None:
    sha = _strand(env)
    before = _snapshot(env.slot)
    ex = FakeExecutor()
    res = _runner(env, ex, git=_git_failing("push")).run(_req(sha=sha, on=NAME), _report(env))
    assert not res.ok and res.git["code"] == "git.push_failed" and ex.calls == []
    assert (res.stranded_sha, res.stranded_on) == (sha, NAME)
    assert "stranded_cleared" not in res.git
    assert _snapshot(env.slot) == before and _lease_free(env)


def test_own_tip_mismatch_parks_local_ahead_without_pushing(env: Env) -> None:
    sha = _strand(env)
    _git(env.slot, "switch", "-q", BRANCH)
    _commit(env.slot, "c")  # the tip moved past stranded_sha
    _git(env.slot, "switch", "-q", "main")
    before = _snapshot(env.slot)
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(sha=sha, on=NAME), _report(env))
    assert res.git["code"] == "git.local_ahead" and ex.calls == []
    assert not _remote_has(env, sha) and _snapshot(env.slot) == before


def test_own_remote_not_ancestor_parks_diverged(env: Env) -> None:
    sha = _strand(env)
    other = env.origin.parent / "other"
    _git(env.origin.parent, "clone", "-q", "-b", BRANCH, str(env.origin), str(other))
    _commit(other, "z")
    _git(other, "push", "-q", "origin", f"refs/heads/{BRANCH}:refs/heads/{BRANCH}")
    before = _snapshot(env.slot)
    res = _runner(env, FakeExecutor()).run(_req(sha=sha, on=NAME), _report(env))
    assert res.git["code"] == "git.diverged" and _snapshot(env.slot) == before


def test_own_object_nowhere_parks_stranded_commits_without_a_lease(env: Env) -> None:
    spy, ex = SpyLeases(), FakeExecutor()
    res = _runner(env, ex, leases=spy).run(_req(sha="0" * 40, on=NAME), _report(env))
    assert res.git["code"] == "git.stranded_commits" and "stranded_on=" + NAME in (res.error or "")
    assert spy.acquired == [] and ex.calls == []


def test_manual_push_clears_the_record_on_the_next_turn(env: Env) -> None:
    sha = _strand(env)
    _git(env.slot, "push", "-q", "origin", f"refs/heads/{BRANCH}:refs/heads/{BRANCH}")
    res = _runner(env, FakeExecutor()).run(_req(sha=sha, on=NAME), _report(env))
    assert res.ok and res.git["stranded_cleared"] is True and res.git["stranded_pushed"] is False


def test_recovery_then_new_stranded_commit_does_not_clear(env: Env) -> None:
    """Recovery pushes A, the turn strands B: B's record must survive, nothing is cleared."""
    sha = _strand(env)
    new = "b" * 40
    res = _runner(env, FakeExecutor(strands=new)).run(_req(sha=sha, on=NAME), _report(env))
    assert _remote_has(env, sha)  # A was recovered
    assert res.git["stranded_cleared"] is False and res.git["stranded_cleared_sha"] == sha
    assert (res.stranded_sha, res.stranded_on) == (new, NAME)


def test_recovery_with_no_new_record_clears_and_names_the_sha(env: Env) -> None:
    sha = _strand(env)
    res = _runner(env, FakeExecutor()).run(_req(sha=sha, on=NAME), _report(env))
    assert res.git["stranded_cleared"] is True and res.git["stranded_cleared_sha"] == sha
    assert res.stranded_sha is None


def _delete_remote_branch(env: Env) -> None:
    subprocess.run(["git", "branch", "-D", BRANCH], cwd=env.origin, check=True, capture_output=True)


@pytest.mark.parametrize("on", [NAME, "sg-voxel-dev-01"])
def test_deleted_remote_branch_does_not_clear(env: Env, on: str) -> None:
    """The tracking ref once contained the sha; the remote branch is then deleted."""
    sha = _strand(env)
    _git(env.slot, "push", "-q", "origin", f"refs/heads/{BRANCH}:refs/heads/{BRANCH}")
    _git(env.slot, "fetch", "-q", "origin")
    assert contains(_subprocess_git, env.slot, "origin", BRANCH, sha, remote_present=True)
    _delete_remote_branch(env)
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(sha=sha, on=on), _report(env))
    assert not res.ok and ex.calls == [] and "stranded_cleared" not in res.git
    expected = "git.local_ahead" if on == NAME else "git.stranded_commits"
    assert res.git["code"] == expected
    assert (res.stranded_sha, res.stranded_on) == (sha, on)
    assert not _remote_has(env, sha)  # nothing was pushed: a new branch is not recreated
    assert _lease_free(env)


@pytest.mark.parametrize("on", [NAME, "sg-voxel-dev-01"])
def test_deleted_branch_outside_fetch_refspec_does_not_clear(env: Env, on: str) -> None:
    """A stale tracking ref that ``fetch --prune`` cannot reach (the configured refspec was
    narrowed to ``main``) still holds the sha after the remote branch is deleted."""
    sha = _strand(env)
    _git(env.slot, "push", "-q", "origin", f"refs/heads/{BRANCH}:refs/heads/{BRANCH}")
    _git(env.slot, "fetch", "-q", "origin")
    _git(env.slot, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    _delete_remote_branch(env)
    _git(env.slot, "fetch", "-q", "--prune", "origin")
    stale = _git(env.slot, "rev-parse", f"refs/remotes/origin/{BRANCH}")
    assert stale == sha  # the precondition: prune left the stale ref in place
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(sha=sha, on=on), _report(env))
    assert not res.ok and ex.calls == [] and "stranded_cleared" not in res.git
    expected = "git.local_ahead" if on == NAME else "git.stranded_commits"
    assert res.git["code"] == expected
    assert (res.stranded_sha, res.stranded_on) == (sha, on)
    assert not _remote_has(env, sha)
    assert _lease_free(env)


def test_present_branch_outside_fetch_refspec_is_refreshed(env: Env) -> None:
    """The explicit refspec refreshes a tracking ref the configured refspec does not cover: a
    remote branch that moved on is judged from its current tip, not the stale ref."""
    sha = _strand(env)
    _git(env.slot, "push", "-q", "origin", f"refs/heads/{BRANCH}:refs/heads/{BRANCH}")
    _git(env.slot, "fetch", "-q", "origin")
    _git(env.slot, "config", "remote.origin.fetch", "+refs/heads/main:refs/remotes/origin/main")
    # The remote branch is rewound to main (sha no longer on it) behind the slot's back.
    main = _git(env.origin, "rev-parse", "refs/heads/main")
    _git(env.origin, "update-ref", f"refs/heads/{BRANCH}", main)
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(sha=sha, on="sg-voxel-dev-01"), _report(env))
    assert res.git["code"] == "git.stranded_commits" and ex.calls == []
    assert _git(env.slot, "rev-parse", f"refs/remotes/origin/{BRANCH}") == main


def test_probe_remote_branch_maps_exit_codes(env: Env) -> None:
    _strand(env)
    assert probe_remote_branch(_subprocess_git, env.slot, "origin", BRANCH) is True
    assert probe_remote_branch(_subprocess_git, env.slot, "origin", "loop/none") is False
    # ``ls-remote`` matches patterns by tail: a longer ref ending in the name is not the branch.
    _git(env.slot, "push", "-q", "origin", f"refs/heads/main:refs/heads/x/{BRANCH}")
    _delete_remote_branch(env)
    assert probe_remote_branch(_subprocess_git, env.slot, "origin", BRANCH) is False
    with pytest.raises(GitProbeError):
        probe_remote_branch(_git_failing("ls-remote", 128), env.slot, "origin", BRANCH)


def test_remote_probe_failure_parks_fetch_failed(env: Env) -> None:
    sha = _strand(env)
    ex = FakeExecutor()
    res = _runner(env, ex, git=_git_failing("ls-remote", 128)).run(
        _req(sha=sha, on=NAME), _report(env)
    )
    assert res.git["code"] == "git.fetch_failed" and ex.calls == []
    assert _lease_free(env)


def _probe_failing(kind: str) -> GitRunner:
    """Fail only the object probe (``rev-parse ... <sha>^{commit}``)."""

    def runner(repo: Path, args: Sequence[str], timeout: float) -> GitResult:
        if args and args[0] == "rev-parse" and args[-1].endswith("^{commit}"):
            if kind == "timeout":
                raise subprocess.TimeoutExpired(["git", *args], timeout)
            if kind == "oserror":
                raise FileNotFoundError("git")
            return GitResult(128, "", "fatal: probe broken (test)")
        return _subprocess_git(repo, args, timeout)

    return runner


@pytest.mark.parametrize("kind", ["timeout", "oserror", "exit128"])
@pytest.mark.parametrize("on", [NAME, "sg-voxel-dev-01"])
def test_object_probe_failure_parks_branch_resolve_failed(env: Env, kind: str, on: str) -> None:
    """A probe that never completed is not "the object is absent" (no git.stranded_commits)."""
    sha = _strand(env)
    spy, ex = SpyLeases(), FakeExecutor()
    leases: SlotLeases | None = spy if on == NAME else None
    res = _runner(env, ex, git=_probe_failing(kind), leases=leases).run(
        _req(sha=sha, on=on), _report(env)
    )
    assert res.git["code"] == "git.branch_resolve_failed" and ex.calls == []
    assert (res.stranded_sha, res.stranded_on) == (sha, on)
    if on == NAME:
        assert spy.acquired == []  # the owner's candidate filter stopped before any lease
    else:
        assert _lease_free(env)


def test_has_commit_maps_exit_codes(env: Env) -> None:
    sha = _strand(env)
    assert has_commit(_subprocess_git, env.slot, sha) is True
    assert has_commit(_subprocess_git, env.slot, "2" * 40) is False
    with pytest.raises(GitProbeError):
        has_commit(_probe_failing("exit128"), env.slot, sha)
    with pytest.raises(GitProbeError):
        has_commit(_subprocess_git, env.root, sha)  # not a repository: exit 128, not "absent"


# -- §7 (e) safety net on another executor ---------------------------------------------------------


def test_other_executor_without_the_object_parks_stranded_commits(env: Env) -> None:
    _git(env.slot, "switch", "-q", "-c", BRANCH)
    _git(env.slot, "push", "-q", "origin", f"refs/heads/{BRANCH}:refs/heads/{BRANCH}")
    _git(env.slot, "switch", "-q", "main")
    before = _snapshot(env.slot)
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(sha="1" * 40, on="sg-voxel-dev-01"), _report(env))
    assert res.git["code"] == "git.stranded_commits" and ex.calls == []
    assert "stranded_on=sg-voxel-dev-01" in (res.error or "")
    assert _snapshot(env.slot) == before and _lease_free(env)


def test_other_executor_with_the_commit_on_remote_proceeds_and_clears(env: Env) -> None:
    sha = _strand(env)
    _git(env.slot, "push", "-q", "origin", f"refs/heads/{BRANCH}:refs/heads/{BRANCH}")
    ex = FakeExecutor()
    res = _runner(env, ex).run(_req(sha=sha, on="sg-voxel-dev-01"), _report(env))
    assert res.ok and ex.calls and res.git["stranded_cleared"] is True


def test_other_executor_git_error_parks_branch_resolve_failed(env: Env) -> None:
    sha = _strand(env)
    ex = FakeExecutor()
    res = _runner(env, ex, git=_git_failing("merge-base", 128)).run(
        _req(sha=sha, on="sg-voxel-dev-01"), _report(env)
    )
    assert res.git["code"] == "git.branch_resolve_failed" and ex.calls == []


@pytest.mark.parametrize(("rc", "expected"), [(0, True), (1, False), (128, None)])
def test_contains_maps_exit_codes(env: Env, rc: int, expected: bool | None) -> None:
    sha = _strand(env)

    def git(repo: Path, args: Sequence[str], timeout: float) -> GitResult:
        if args[0] == "merge-base":
            return GitResult(rc, "", "")
        return _subprocess_git(repo, args, timeout)

    if expected is None:
        with pytest.raises(GitProbeError):
            contains(git, env.slot, "origin", BRANCH, sha, remote_present=True)
    else:
        assert contains(git, env.slot, "origin", BRANCH, sha, remote_present=True) is expected
    no_object = contains(_subprocess_git, env.slot, "origin", BRANCH, "2" * 40, remote_present=True)
    assert no_object is False
    # The remote's answer wins over a tracking ref that holds the sha.
    assert contains(_subprocess_git, env.slot, "origin", BRANCH, sha, remote_present=False) is False


def test_fetch_failure_parks_fetch_failed(env: Env) -> None:
    sha = _strand(env)
    res = _runner(env, FakeExecutor(), git=_git_failing("fetch")).run(
        _req(sha=sha, on=NAME), _report(env)
    )
    assert res.git["code"] == "git.fetch_failed"


def test_stranded_without_branch_parks_branch_resolve_failed(env: Env) -> None:
    sha = _strand(env)
    res = _runner(env, FakeExecutor()).run(_req(sha=sha, on=NAME, branch=None), _report(env))
    assert res.git["code"] == "git.branch_resolve_failed"


def test_no_stranded_path_changes_the_working_tree(env: Env) -> None:
    """Every §7 (e) stop and the recovery leave status, HEAD, branch and stash list as they were."""
    sha = _strand(env)
    (env.slot / "untracked-but-ignored-by-check").write_text("x", encoding="utf-8")
    before = _snapshot(env.slot)
    cases = [
        (_req(sha=sha, on=NAME), _git_failing("push")),
        (_req(sha="3" * 40, on=NAME), _subprocess_git),
        (_req(sha=sha, on="sg-voxel-dev-01"), _subprocess_git),
        (_req(sha=sha, on="sg-voxel-dev-01"), _git_failing("merge-base", 128)),
        (_req(sha=sha, on=NAME), _subprocess_git),  # recovery push succeeds
    ]
    for req, git in cases:
        _runner(env, FakeExecutor(), git=git).run(req, _report(env))
        assert _snapshot(env.slot) == before
