"""GitVersionSync against real temporary git repos (ADR-2026-10-09-23 D10 / D11; unit 4b)."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from spirrow_mindwire.config import ExecutorLocalConfig
from spirrow_mindwire.executor_pool.executor_report import ExecutorReport
from spirrow_mindwire.executor_pool.executor_tick import ExecutorTick, VersionSyncError
from spirrow_mindwire.executor_pool.git_version_sync import GitVersionSync


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _commit(repo: Path, name: str) -> None:
    (repo / name).write_text(name, encoding="utf-8")
    _git(repo, "add", name)
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@e", "commit", "-q", "-m", name)


def _tag(repo: Path, tag: str) -> None:
    _git(repo, "-c", "user.name=t", "-c", "user.email=t@e", "tag", "-a", tag, "-m", tag)


@pytest.fixture
def repos(tmp_path: Path) -> tuple[Path, Path]:
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, "init", "-q", "-b", "main")
    _commit(origin, "a")
    _tag(origin, "executor/v1.0.0")
    code = tmp_path / "code"
    _git(tmp_path, "clone", "-q", str(origin), str(code))
    _git(code, "-c", "advice.detachedHead=false", "checkout", "-q", "--detach", "executor/v1.0.0")
    return origin, code


def test_running_version_is_the_exact_tag(repos: tuple[Path, Path]) -> None:
    _, code = repos
    assert GitVersionSync(code).running_version() == "executor/v1.0.0"


def test_untagged_head_has_no_running_version(repos: tuple[Path, Path]) -> None:
    _, code = repos
    _git(code, "checkout", "-q", "main")
    _commit(code, "b")
    assert GitVersionSync(code).running_version() is None


def test_latest_tag_fetches_and_sorts_by_version(repos: tuple[Path, Path]) -> None:
    origin, code = repos
    for tag, f in (("executor/v1.2.0", "b"), ("executor/v1.10.0", "c"), ("other/v9.0.0", "d")):
        _commit(origin, f)
        _tag(origin, tag)
    assert GitVersionSync(code).latest_tag() == "executor/v1.10.0"


def test_running_version_is_fixed_at_construction(repos: tuple[Path, Path]) -> None:
    """After sync_to moves the checkout, the object still names the code it started from."""
    origin, code = repos
    _commit(origin, "b")
    _tag(origin, "executor/v1.1.0")
    sync = GitVersionSync(code)
    assert sync.latest_tag() == "executor/v1.1.0"
    sync.sync_to("executor/v1.1.0")
    assert _git(code, "describe", "--tags", "--exact-match") == "executor/v1.1.0"
    assert sync.running_version() == "executor/v1.0.0"
    assert GitVersionSync(code).running_version() == "executor/v1.1.0"


def test_sync_refuses_a_modified_checkout(repos: tuple[Path, Path]) -> None:
    origin, code = repos
    _commit(origin, "b")
    _tag(origin, "executor/v1.1.0")
    (code / "a").write_text("local edit", encoding="utf-8")
    sync = GitVersionSync(code)
    sync.latest_tag()
    with pytest.raises(VersionSyncError, match="tracked modifications"):
        sync.sync_to("executor/v1.1.0")
    assert (code / "a").read_text(encoding="utf-8") == "local edit"
    assert _git(code, "describe", "--tags", "--exact-match") == "executor/v1.0.0"


def test_unreachable_remote_is_a_sync_error(repos: tuple[Path, Path], tmp_path: Path) -> None:
    _, code = repos
    _git(code, "remote", "set-url", "origin", str(tmp_path / "missing"))
    with pytest.raises(VersionSyncError):
        GitVersionSync(code).latest_tag()


def test_unknown_tag_is_a_sync_error(repos: tuple[Path, Path]) -> None:
    _, code = repos
    with pytest.raises(VersionSyncError):
        GitVersionSync(code).sync_to("executor/v9.9.9")


# -- PR #662 gate round 1, Obj-1-1: subprocess failures are sync errors ---------------------------


def _raise_timeout(*_a: object, **_k: object) -> object:
    raise subprocess.TimeoutExpired(cmd=["git", "fetch"], timeout=300)


def _raise_no_git(*_a: object, **_k: object) -> object:
    raise FileNotFoundError("git")


@pytest.mark.parametrize("boom", [_raise_timeout, _raise_no_git])
def test_git_timeout_and_os_error_are_sync_errors(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, boom: object
) -> None:
    _, code = repos
    sync = GitVersionSync(code)  # built with working git
    monkeypatch.setattr(subprocess, "run", boom)
    with pytest.raises(VersionSyncError):
        sync.latest_tag()
    with pytest.raises(VersionSyncError):
        sync.sync_to("executor/v1.0.0")


@pytest.mark.parametrize("boom", [_raise_timeout, _raise_no_git])
def test_construction_git_failure_is_reported_by_latest_tag(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, boom: object
) -> None:
    _, code = repos
    monkeypatch.setattr(subprocess, "run", boom)
    sync = GitVersionSync(code)  # does not raise
    assert sync.running_version() is None
    with pytest.raises(VersionSyncError, match="running version unknown"):
        sync.latest_tag()


def test_tick_reports_a_git_timeout_as_sync_failed(
    repos: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _, code = repos
    sync = GitVersionSync(code)
    monkeypatch.setattr(subprocess, "run", _raise_timeout)
    published: list[ExecutorReport] = []

    class Port:
        def publish_report(self, report: ExecutorReport) -> None:
            published.append(report)

        def __getattr__(self, name: str) -> object:
            raise AssertionError(f"unexpected port call {name}")

    root = tmp_path / "slots"
    (root / "p" / "slot-01").mkdir(parents=True)
    out = ExecutorTick(
        config=ExecutorLocalConfig(name="x", projects={"p": "p"}),
        slots_root=root,
        slots_per_repo=1,
        port=Port(),  # type: ignore[arg-type]
        sync=sync,
        runner=None,  # type: ignore[arg-type]
        check=lambda _p: None,
        leased=dict,
        clock=lambda: 1.0,
    ).run()
    assert out.status == "sync_failed" and out.alerts
    assert "timed out" in (out.detail or "")
    assert len(published) == 1 and published[0].sync_failed is True
