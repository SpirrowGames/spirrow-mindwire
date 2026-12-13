"""Preflight P4 — the develop branch flow (T-enforce-develop-branch-flow-all-repos D2).

Design: Bohr msg-11656 §D2, Obj-1-4 / Obj-1-7 in msg-11658, unchanged through v0.8; S2 scope
msg-11711. P4a: the remote is asked whether develop exists (``git ls-remote``), then the tracking
ref is fetched explicitly — a failed fetch or probe defers (``develop_check_unavailable``, no
"create develop" task), only the remote answering "no such branch" refuses
(``develop_branch_missing`` with the task; PR #693 gate round 1 Obj-2). P4b: default branch is
main. P4c: no ruleset on develop.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import loop_runner
from spirrow_mindwire.conductor.gate_records import MERGE_SELF_INSTRUCTION
from spirrow_mindwire.config import Stage3LoopConfig
from spirrow_mindwire.preflight import (
    DEVELOP_BRANCH_MISSING,
    DEVELOP_CHECK_UNAVAILABLE,
    DEVELOP_TRACKING_REFSPEC,
    PreflightDeferredError,
    PreflightError,
    preflight_develop_flow,
)

_URL = "https://github.com/SpirrowGames/spirrow-x.git"
_REPO = "repos/SpirrowGames/spirrow-x"


def _api(responses: dict[str, Any]) -> Any:
    def _call(endpoint: str, timeout_s: float = 30.0) -> Any:
        if endpoint not in responses:
            raise RuntimeError(f"no fake for {endpoint}")
        value = responses[endpoint]
        if isinstance(value, BaseException):
            raise value
        return value

    return _call


def _healthy() -> dict[str, Any]:
    return {_REPO: {"default_branch": "main"}, f"{_REPO}/rules/branches/develop": []}


class _Git:
    def __init__(
        self,
        *,
        fetch_error: Exception | None = None,
        has_develop: bool = True,
        probe_error: Exception | None = None,
        tracking_after_fetch: bool | None = None,
        probe_cost: float = 0.0,
        fetch_cost: float = 0.0,
    ) -> None:
        self.now = 0.0
        self.probe_cost = probe_cost
        self.fetch_cost = fetch_cost
        self.timeouts: list[float] = []
        self.fetch_error = fetch_error
        self.has_develop = has_develop
        self.probe_error = probe_error
        self.tracking_after_fetch = (
            has_develop if tracking_after_fetch is None else (tracking_after_fetch)
        )
        self.calls: list[list[str]] = []
        self.reads: list[str] = []
        self.probes: list[str] = []

    def clock(self) -> float:
        return self.now

    def probe(self, _repo: Path, branch: str, timeout: float) -> bool:
        self.probes.append(branch)
        self.timeouts.append(timeout)
        self.now += self.probe_cost
        if self.probe_error is not None:
            raise self.probe_error
        return self.has_develop

    def run(self, _repo: Path, args: list[str], timeout: float) -> None:
        self.calls.append(args)
        self.timeouts.append(timeout)
        self.now += self.fetch_cost
        if self.fetch_error is not None:
            raise self.fetch_error

    def has_ref(self, _repo: Path, ref: str) -> bool:
        self.reads.append(ref)
        return self.tracking_after_fetch


def _p4(tmp_path: Path, git: _Git, responses: dict[str, Any] | None = None) -> None:
    preflight_develop_flow(
        tmp_path,
        api_caller=_api(_healthy() if responses is None else responses),
        remote_reader=lambda _p: [("origin", _URL)],
        git_runner=git.run,
        ref_reader=git.has_ref,
        remote_branch_probe=git.probe,
        clock=git.clock,
        sleep=lambda _s: None,
    )


def test_passes_when_develop_exists_default_is_main_and_no_ruleset(tmp_path: Path) -> None:
    git = _Git()
    _p4(tmp_path, git)
    # The remote is asked, and the tracking ref is fetched explicitly before it is read (PR #693
    # gate round 1 Obj-2). No broad fetch runs first (round 2 Obj-3).
    assert git.calls == [["fetch", "origin", DEVELOP_TRACKING_REFSPEC]]
    assert git.probes == ["develop"]
    assert git.reads == ["refs/remotes/origin/develop"]


def test_missing_develop_refuses_with_the_create_task(tmp_path: Path) -> None:
    with pytest.raises(PreflightError) as ei:
        _p4(tmp_path, _Git(has_develop=False))
    assert ei.value.check == "P4"
    assert ei.value.detail.startswith(DEVELOP_BRANCH_MISSING)
    assert "SpirrowGames/spirrow-x に main の先端から develop を作る" in ei.value.detail
    assert "do not fall back to main" in ei.value.detail


@pytest.mark.parametrize(
    "error",
    [
        subprocess.CalledProcessError(128, ["git", "fetch"], stderr="fatal: Authentication failed"),
        subprocess.TimeoutExpired(["git", "fetch"], 120.0),
    ],
)
def test_failed_fetch_defers_without_the_create_task(tmp_path: Path, error: Exception) -> None:
    # Obj-1-4: a failed fetch of an existing develop is not a missing develop.
    git = _Git(fetch_error=error, has_develop=True)
    with pytest.raises(PreflightDeferredError) as ei:
        _p4(tmp_path, git)
    assert ei.value.reason == DEVELOP_CHECK_UNAVAILABLE
    assert "develop を作る" not in str(ei.value)
    assert git.reads == []  # a stale ref is never read as evidence


def test_failed_remote_probe_defers_without_the_create_task(tmp_path: Path) -> None:
    # An ls-remote that could not answer (exit 128, timeout) is not "no such branch".
    error = subprocess.CalledProcessError(128, ["git", "ls-remote"], stderr="fatal: unreachable")
    git = _Git(probe_error=error, has_develop=False)
    with pytest.raises(PreflightDeferredError) as ei:
        _p4(tmp_path, git)
    assert ei.value.reason == DEVELOP_CHECK_UNAVAILABLE
    assert "develop を作る" not in str(ei.value)
    assert git.reads == []


def test_tracking_ref_absent_after_explicit_fetch_defers(tmp_path: Path) -> None:
    # The remote has develop, so its absence from the clone is never read as a missing branch.
    git = _Git(has_develop=True, tracking_after_fetch=False)
    with pytest.raises(PreflightDeferredError) as ei:
        _p4(tmp_path, git)
    assert ei.value.reason == DEVELOP_CHECK_UNAVAILABLE
    assert "develop を作る" not in str(ei.value)


def test_git_operations_share_the_deadline(tmp_path: Path) -> None:
    # PR #693 gate round 2 Obj-3: a 90 s probe leaves 60 s of the 150 s shared deadline, so the
    # explicit fetch is capped at 60 s rather than given a fresh 120 s.
    git = _Git(probe_cost=90.0)
    _p4(tmp_path, git)
    assert git.timeouts == [120.0, 60.0]


def test_exhausted_deadline_defers_before_the_fetch(tmp_path: Path) -> None:
    # A probe that used up the whole shared deadline leaves nothing for the fetch: it is never
    # started, and the run is deferred — never refused as a missing develop.
    git = _Git(probe_cost=150.0)
    with pytest.raises(PreflightDeferredError) as ei:
        _p4(tmp_path, git)
    assert ei.value.reason == DEVELOP_CHECK_UNAVAILABLE
    assert "develop を作る" not in str(ei.value)
    assert git.calls == []
    assert git.reads == []


def test_default_branch_not_main_refuses(tmp_path: Path) -> None:
    responses = _healthy() | {_REPO: {"default_branch": "develop"}}
    with pytest.raises(PreflightError) as ei:
        _p4(tmp_path, _Git(), responses)
    assert ei.value.check == "P4" and "P4b" in ei.value.detail


def test_a_ruleset_on_develop_refuses(tmp_path: Path) -> None:
    responses = _healthy() | {
        f"{_REPO}/rules/branches/develop": [{"type": "pull_request", "ruleset_id": 42}]
    }
    with pytest.raises(PreflightError) as ei:
        _p4(tmp_path, _Git(), responses)
    assert ei.value.check == "P4" and "P4c" in ei.value.detail and "42" in ei.value.detail


def test_transient_api_failure_defers(tmp_path: Path) -> None:
    transient = subprocess.CalledProcessError(1, ["gh"], stderr="HTTP 502: Bad Gateway")
    responses = _healthy() | {f"{_REPO}/rules/branches/develop": transient}
    with pytest.raises(PreflightDeferredError) as ei:
        _p4(tmp_path, _Git(), responses)
    assert ei.value.reason == DEVELOP_CHECK_UNAVAILABLE


def test_terminal_api_failure_refuses(tmp_path: Path) -> None:
    responses = _healthy() | {_REPO: RuntimeError("HTTP 404: Not Found")}
    with pytest.raises(PreflightError) as ei:
        _p4(tmp_path, _Git(), responses)
    assert ei.value.check == "P4"


def test_real_git_refuses_a_develop_deleted_on_the_remote(tmp_path: Path) -> None:
    # The default runner, probe and ref reader against real repositories: develop deleted on the
    # remote is refused by the remote probe, whatever the clone's tracking ref still says
    # (Obj-1-7).
    def git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "clone"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    git(
        seed,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    git(seed, "push", "-q", str(remote), "main", "main:develop")
    git(tmp_path, "clone", "-q", str(remote), str(clone))

    def run(path: Path) -> None:
        preflight_develop_flow(
            path,
            api_caller=_api(_healthy()),
            remote_reader=lambda _p: [("origin", _URL)],
            sleep=lambda _s: None,
        )

    run(clone)
    git(seed, "push", "-q", str(remote), ":develop")
    with pytest.raises(PreflightError) as ei:
        run(clone)
    assert ei.value.detail.startswith(DEVELOP_BRANCH_MISSING)


def test_real_git_single_branch_clone_with_develop_passes(tmp_path: Path) -> None:
    # PR #693 gate round 1 Obj-2: a clone whose fetch refspec names only main fetches without
    # obtaining develop. P4a asks the remote, so it passes, and it leaves the tracking ref in the
    # clone for gh guard D1 to read.
    def git(cwd: Path, *args: str) -> None:
        subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True)

    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "clone"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    git(
        seed,
        "-c",
        "user.name=t",
        "-c",
        "user.email=t@t",
        "commit",
        "-q",
        "--allow-empty",
        "-m",
        "x",
    )
    git(seed, "push", "-q", str(remote), "main", "main:develop")
    git(tmp_path, "clone", "-q", "--single-branch", "--branch", "main", str(remote), str(clone))
    tracking = ["git", "-C", str(clone), "show-ref", "--verify", "--quiet"]
    assert subprocess.run([*tracking, "refs/remotes/origin/develop"]).returncode == 1

    preflight_develop_flow(
        clone,
        api_caller=_api(_healthy()),
        remote_reader=lambda _p: [("origin", _URL)],
        sleep=lambda _s: None,
    )
    assert subprocess.run([*tracking, "refs/remotes/origin/develop"]).returncode == 0


def test_loop_runner_preflight_runs_p4_after_p0_to_p3(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []

    def _gate(_p: Path) -> list[str]:
        order.append("gate")
        return []

    monkeypatch.setattr(loop_runner, "preflight_gate", _gate)

    def _p4_refuses(_p: Path) -> None:
        order.append("p4")
        raise PreflightError("develop_branch_missing: x", check="P4")

    monkeypatch.setattr(loop_runner, "preflight_develop_flow", _p4_refuses)
    with pytest.raises(PreflightError) as ei:
        loop_runner._preflight(Stage3LoopConfig(repo_dir=tmp_path))
    assert order == ["gate", "p4"] and ei.value.check == "P4"


def test_real_git_single_branch_clone_refreshes_develop_after_preflight(tmp_path: Path) -> None:
    # PR #693 gate round 2 Obj-2: after P4 admits a single-branch clone, remote develop advances.
    # A bare `git fetch origin develop` would leave origin/develop stale there (only FETCH_HEAD
    # moves); MERGE-SELF's procedure fetches with the explicit tracking refspec, which refreshes
    # it, so merge preparation and recovery never judge against an obsolete develop.
    def git(cwd: Path, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
        )
        return done.stdout.strip()

    ident = ["-c", "user.name=t", "-c", "user.email=t@t"]
    remote = tmp_path / "remote.git"
    seed = tmp_path / "seed"
    clone = tmp_path / "clone"
    git(tmp_path, "init", "-q", "--bare", str(remote))
    git(tmp_path, "init", "-q", "-b", "main", str(seed))
    git(seed, *ident, "commit", "-q", "--allow-empty", "-m", "x")
    git(seed, "push", "-q", str(remote), "main", "main:develop")
    git(tmp_path, "clone", "-q", "--single-branch", "--branch", "main", str(remote), str(clone))
    preflight_develop_flow(
        clone,
        api_caller=_api(_healthy()),
        remote_reader=lambda _p: [("origin", _URL)],
        sleep=lambda _s: None,
    )
    old = git(clone, "rev-parse", "refs/remotes/origin/develop")

    git(seed, *ident, "commit", "-q", "--allow-empty", "-m", "y")
    git(seed, "push", "-q", str(remote), "main:develop")
    new = git(seed, "rev-parse", "HEAD")
    assert new != old

    git(clone, "fetch", "-q", "origin", "develop")  # the old step 3a: origin/develop stays stale
    assert git(clone, "rev-parse", "refs/remotes/origin/develop") == old
    fetch = f'git fetch origin "{DEVELOP_TRACKING_REFSPEC}"'
    assert f"`{fetch}`" in MERGE_SELF_INSTRUCTION  # step 3a
    assert f'`{fetch} "refs/pull/<n>/head"`' in MERGE_SELF_INSTRUCTION  # step 2b
    assert "`git fetch origin develop" not in MERGE_SELF_INSTRUCTION
    git(clone, "fetch", "-q", "origin", DEVELOP_TRACKING_REFSPEC)
    assert git(clone, "rev-parse", "refs/remotes/origin/develop") == new
