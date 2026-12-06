"""The executor's version, read from git tags (ADR-2026-10-09-23 D10 / D11; unit 4b).

``executor/vX.Y.Z`` annotated tags are the version (D10). The executor's *code checkout* — the
clone this mindwire process was started from, not a slot — follows the newest one (D11).

**The running version is read once, when this object is built**, before any sync. A sync moves
the files on disk but not the code already loaded into this process, so the tag the checkout
sits on *after* a sync says nothing about what this process runs (Einstein's go on thread
T-adr23-unit4-remote-executors-voxel-dev-and-proof-dev). :class:`ExecutorTick` therefore takes no
request on a tick that switched; the next tick is a new process on the new code. Pinned by
``tests/test_executor_git_version_sync.py::test_running_version_is_fixed_at_construction``.

The sync never discards anything: a checkout with tracked modifications is refused, and the
move is a plain ``git checkout --detach <tag>`` (no reset, no clean, no stash). Pinned by
``tests/test_executor_git_version_sync.py::test_sync_refuses_a_modified_checkout``. Dependency
installation after a switch is not done here.
"""

from __future__ import annotations

import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path

from .executor_tick import VersionSyncError

TAG_PATTERN = "executor/v*"

Git = Callable[[Path, Sequence[str]], "subprocess.CompletedProcess[str]"]


def _run_git(cwd: Path, args: Sequence[str]) -> subprocess.CompletedProcess[str]:
    """Run git; a timeout or an OS error (no git, no directory) becomes :class:`VersionSyncError`.

    A non-zero exit is returned, not raised; the caller decides what it means. Pinned by
    ``tests/test_executor_git_version_sync.py::test_git_timeout_and_os_error_are_sync_errors``.
    """
    try:
        return subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise VersionSyncError(f"git {' '.join(args[:2])} timed out after {exc.timeout}s") from exc
    except OSError as exc:
        raise VersionSyncError(f"git {' '.join(args[:2])} could not run: {exc}") from exc


class GitVersionSync:
    def __init__(self, code_dir: Path, *, git: Git = _run_git, remote: str = "origin") -> None:
        self._dir = code_dir
        self._git = git
        self._remote = remote
        # A failure to read the running version is kept, not raised, so the tick can report it
        # as a sync failure (latest_tag raises it) instead of crashing before it starts. Pinned by
        # ``tests/test_executor_git_version_sync.py::
        # test_construction_git_failure_is_reported_by_latest_tag``.
        self._discovery_error: str | None = None
        try:
            self._running = self._exact_tag()
        except VersionSyncError as exc:
            self._running = None
            self._discovery_error = f"running version unknown: {exc}"

    def _exact_tag(self) -> str | None:
        r = self._git(
            self._dir, ["describe", "--tags", "--exact-match", "--match", TAG_PATTERN, "HEAD"]
        )
        out = r.stdout.strip()
        return out if r.returncode == 0 and out else None

    def running_version(self) -> str | None:
        return self._running

    def latest_tag(self) -> str | None:
        if self._discovery_error is not None:
            raise VersionSyncError(self._discovery_error)
        fetch = self._git(
            self._dir,
            ["fetch", "--no-tags", self._remote, "+refs/tags/executor/*:refs/tags/executor/*"],
        )
        if fetch.returncode != 0:
            raise VersionSyncError(_summary(fetch))
        listed = self._git(self._dir, ["tag", "--list", TAG_PATTERN, "--sort=-v:refname"])
        if listed.returncode != 0:
            raise VersionSyncError(_summary(listed))
        for line in listed.stdout.splitlines():
            if line.strip():
                return line.strip()
        return None

    def sync_to(self, tag: str) -> None:
        status = self._git(self._dir, ["status", "--porcelain", "--untracked-files=no"])
        if status.returncode != 0:
            raise VersionSyncError(_summary(status))
        if status.stdout.strip():
            raise VersionSyncError("code checkout has tracked modifications; not moving it")
        co = self._git(self._dir, ["-c", "advice.detachedHead=false", "checkout", "--detach", tag])
        if co.returncode != 0:
            raise VersionSyncError(_summary(co))


def _summary(r: subprocess.CompletedProcess[str]) -> str:
    text = " ".join((r.stderr or r.stdout or "").split())
    return f"git {' '.join(str(a) for a in r.args[1:3])} exit {r.returncode}: {text[:300] or '-'}"
