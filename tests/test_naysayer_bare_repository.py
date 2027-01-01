"""PR 1b: the gate's bare repository copy and the PR-head fetch."""

from __future__ import annotations

import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from spirrow_mindwire.naysayer import bare_repository as br

SLUG = "acme/widget#7"


def _git(cwd: Path, *args: str) -> str:
    out = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return out.stdout.strip()


@pytest.fixture()
def upstream(tmp_path: Path) -> tuple[Path, str]:
    """A local "GitHub": a bare repo with ``refs/pull/7/head`` pointing at a commit."""
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "-q", "-b", "main")
    _git(work, "config", "user.email", "t@example.invalid")
    _git(work, "config", "user.name", "t")
    (work / "a.py").write_text("x = 1\n", encoding="utf-8")
    _git(work, "add", "a.py")
    _git(work, "commit", "-q", "-m", "one")
    head = _git(work, "rev-parse", "HEAD")
    remote = tmp_path / "remote.git"
    _git(tmp_path, "clone", "-q", "--bare", str(work), str(remote))
    _git(remote, "update-ref", "refs/pull/7/head", head)
    return remote, head


def _redirecting_git(remote: Path, calls: list[list[str]] | None = None) -> br.Git:
    """Real git, with the GitHub URL rewritten to ``remote`` at transport time only.

    ``insteadOf`` leaves the stored origin as the GitHub URL, as production stores it.
    """
    env = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": f"url.{remote.as_posix()}.insteadOf",
        "GIT_CONFIG_VALUE_0": br.remote_url(br.parse_pr_slug(SLUG)),
        "GIT_TERMINAL_PROMPT": "0",
    }

    def run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        if calls is not None:
            calls.append(list(args))
        return subprocess.run(["git", *args], capture_output=True, env=env, check=False)

    return run


def test_first_review_clones_bare_and_fetches_the_head(
    tmp_path: Path, upstream: tuple[Path, str]
) -> None:
    remote, head = upstream
    calls: list[list[str]] = []
    data = tmp_path / "data"
    path = br.prepare_pr_head(data, SLUG, head, _redirecting_git(remote, calls))
    assert path == data / "repo-read" / "acme" / "widget.git"
    assert br.is_bare_repository(path, br.default_git())
    assert _git(path, "rev-parse", "refs/mindwire/pr/7") == head
    assert _git(path, "config", "--get", "remote.origin.url") == (
        "https://github.com/acme/widget.git"
    )
    clone = [c for c in calls if c[0] == "clone"]
    assert len(clone) == 1 and "--bare" in clone[0] and "--mirror" not in clone[0]
    assert not any("--filter" in a or "--depth" in a for c in clone for a in c)
    fetch = [c for c in calls if "fetch" in c]
    assert fetch and fetch[0][-1] == "+refs/pull/7/head:refs/mindwire/pr/7"
    # No temporary sibling is left behind after a successful publish.
    assert sorted(p.name for p in path.parent.iterdir()) == ["widget.git"]


def test_second_review_reuses_the_repository(tmp_path: Path, upstream: tuple[Path, str]) -> None:
    remote, head = upstream
    data = tmp_path / "data"
    br.prepare_pr_head(data, SLUG, head, _redirecting_git(remote))
    calls: list[list[str]] = []
    br.prepare_pr_head(data, SLUG, head, _redirecting_git(remote, calls))
    assert not any(c[0] == "clone" for c in calls)


def test_head_mismatch_is_refused(tmp_path: Path, upstream: tuple[Path, str]) -> None:
    remote, _head = upstream
    with pytest.raises(br.BareRepositoryError) as exc:
        br.prepare_pr_head(tmp_path / "d", SLUG, "0" * 40, _redirecting_git(remote))
    assert exc.value.reason == "head_mismatch"


def test_fetch_failure_is_refused(tmp_path: Path, upstream: tuple[Path, str]) -> None:
    remote, head = upstream
    data = tmp_path / "d"
    br.prepare_pr_head(data, SLUG, head, _redirecting_git(remote))
    with pytest.raises(br.BareRepositoryError) as exc:
        br.prepare_pr_head(data, "acme/widget#8", head, _redirecting_git(remote))
    assert exc.value.reason == "fetch_failed"


def test_non_bare_repository_is_refused(tmp_path: Path, upstream: tuple[Path, str]) -> None:
    remote, head = upstream
    data = tmp_path / "d"
    dest = br.bare_repository_dir(data, br.parse_pr_slug(SLUG))
    dest.mkdir(parents=True)
    _git(dest, "init", "-q")
    _git(dest, "remote", "add", "origin", "https://github.com/acme/widget.git")
    # git exits 0 here but prints ``false``: that must not pass as bare.
    out = br.default_git()(["--git-dir", str(dest / ".git"), "rev-parse", "--is-bare-repository"])
    assert out.returncode == 0 and out.stdout.strip() == b"false"
    assert not br.is_bare_repository(dest, br.default_git())
    with pytest.raises(br.BareRepositoryError) as exc:
        br.prepare_pr_head(data, SLUG, head, _redirecting_git(remote))
    assert exc.value.reason == "not_bare"


def test_empty_directory_is_not_reused(tmp_path: Path, upstream: tuple[Path, str]) -> None:
    remote, head = upstream
    data = tmp_path / "d"
    br.bare_repository_dir(data, br.parse_pr_slug(SLUG)).mkdir(parents=True)
    with pytest.raises(br.BareRepositoryError) as exc:
        br.prepare_pr_head(data, SLUG, head, _redirecting_git(remote))
    assert exc.value.reason == "not_bare"


def test_origin_mismatch_is_refused(tmp_path: Path, upstream: tuple[Path, str]) -> None:
    remote, head = upstream
    data = tmp_path / "d"
    path = br.prepare_pr_head(data, SLUG, head, _redirecting_git(remote))
    _git(path, "config", "remote.origin.url", "https://github.com/other/widget.git")
    with pytest.raises(br.BareRepositoryError) as exc:
        br.prepare_pr_head(data, SLUG, head, _redirecting_git(remote))
    assert exc.value.reason == "origin_mismatch"


def test_interrupted_clone_leaves_no_final_dir(tmp_path: Path) -> None:
    def failing(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        if args[0] == "clone":
            Path(args[-1]).mkdir(parents=True)  # a half-written clone
            return subprocess.CompletedProcess(list(args), 128, b"", b"token=secret")
        return subprocess.CompletedProcess(list(args), 0, b"", b"")

    data = tmp_path / "d"
    with pytest.raises(br.BareRepositoryError) as exc:
        br.prepare_pr_head(data, SLUG, "a" * 40, failing)
    assert exc.value.reason == "clone_failed"
    assert not br.bare_repository_dir(data, br.parse_pr_slug(SLUG)).exists()
    # Diagnostics carry the repository, reason and exit code, never git's output.
    assert str(exc.value) == "acme/widget: clone_failed exit=128"


def test_remote_url_carries_no_credentials() -> None:
    url = br.remote_url(br.parse_pr_slug(SLUG))
    assert url == "https://github.com/acme/widget.git"
    assert "@" not in url


@pytest.mark.parametrize(
    "slug", ["acme/widget", "acme/widget#0", "../x#1", "acme/..#1", "acme/w.git#1", "a/b/c#1"]
)
def test_bad_slug_is_refused(slug: str) -> None:
    with pytest.raises(br.BareRepositoryError) as exc:
        br.parse_pr_slug(slug)
    assert exc.value.reason == "bad_slug"
