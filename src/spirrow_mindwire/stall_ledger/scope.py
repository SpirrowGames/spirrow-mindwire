"""Which projects and repositories the stop watchdog looks at.

Spec: T-unified-stop-watchdog (Takahito, 2026-11-30). The watchdog must see every thread and every
PR the loop could be responsible for, not just ``spirrow-mindwire``'s: in November 2026 the ledger
watched one chatroom project and one repository, so stops in lexora / conclair / voxelworld /
playproof were invisible to it (the lexora#115 / #117 and conclair#38 regate stops, the conclair
``no clones entry`` gap).

The scope is derived from ``sweep.json`` -- the file the conductor itself is driven by -- so a
project the loop serves cannot be missing from the watchdog. It is read, never written:

* projects = every key of ``clones``, every ``project`` of ``candidates`` and ``projects``;
* repositories = the ``origin`` remote of each clone in ``clones`` (``owner/name`` of a GitHub URL);
* registered = every ``project/thread_id`` in ``candidates`` (a reason can say "not swept").

A clone whose remote cannot be read is reported in :attr:`LoopScope.problems` (the caller logs it
and the notifier surfaces it), never dropped silently.
"""

from __future__ import annotations

import json
import re
import subprocess
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path

_GITHUB_REMOTE = re.compile(
    r"(?:https://github\.com/|git@github\.com:|ssh://git@github\.com/)"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+?)(?:\.git)?/?\Z"
)

RemoteReader = Callable[[str], str | None]


def git_origin_url(repo_dir: str) -> str | None:
    """``remote.origin.url`` of ``repo_dir``; ``None`` if git cannot say."""
    try:
        done = subprocess.run(
            ["git", "-C", repo_dir, "config", "--get", "remote.origin.url"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    url = done.stdout.strip()
    return url if done.returncode == 0 and url else None


def parse_github_remote(url: str) -> tuple[str, str] | None:
    """``(owner, repo)`` of a GitHub remote URL, ``None`` for anything else."""
    m = _GITHUB_REMOTE.match(url.strip())
    if m is None:
        return None
    return m.group("owner"), m.group("repo")


@dataclass(frozen=True)
class LoopScope:
    projects: tuple[str, ...]
    repos: tuple[tuple[str, str], ...]
    #: project -> clone directory (``sweep.json`` ``clones``).
    clone_by_project: dict[str, str] = field(default_factory=dict)
    #: ``project/thread_id`` of every sweep candidate.
    registered: frozenset[str] = frozenset()
    #: Human-readable problems found while reading the scope.
    problems: tuple[str, ...] = ()


def load_scope(sweep_json: Path, *, remote_of: RemoteReader = git_origin_url) -> LoopScope:
    """Read ``sweep.json``. An unreadable file yields an empty scope with one problem."""
    try:
        data = json.loads(sweep_json.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError) as exc:
        return LoopScope((), (), problems=(f"sweep.json unreadable: {type(exc).__name__}",))
    if not isinstance(data, dict):
        return LoopScope((), (), problems=("sweep.json is not an object",))

    problems: list[str] = []
    projects: list[str] = []

    def add_project(name: object) -> None:
        if isinstance(name, str) and name and name not in projects:
            projects.append(name)

    clones_raw = data.get("clones")
    clones: dict[str, str] = {}
    if isinstance(clones_raw, dict):
        for project, repo_dir in clones_raw.items():
            if isinstance(project, str) and isinstance(repo_dir, str) and repo_dir:
                clones[project] = repo_dir
                add_project(project)
    registered: set[str] = set()
    candidates = data.get("candidates")
    if isinstance(candidates, list):
        for entry in candidates:
            if not isinstance(entry, dict):
                continue
            project = entry.get("project")
            thread_id = entry.get("thread_id")
            add_project(project)
            if isinstance(project, str) and isinstance(thread_id, str) and thread_id:
                registered.add(f"{project}/{thread_id}")
    extra = data.get("projects")
    if isinstance(extra, list):
        for name in extra:
            add_project(name)

    repos: list[tuple[str, str]] = []
    for project, repo_dir in clones.items():
        url = remote_of(repo_dir)
        parsed = parse_github_remote(url) if url is not None else None
        if parsed is None:
            problems.append(f"{project}: clone {repo_dir} has no readable GitHub origin")
            continue
        if parsed not in repos:
            repos.append(parsed)
    # A project with sweep candidates but no clone: the conductor cannot run its implementer or
    # gate its PRs, and the watchdog cannot find its repository (conclair, 2026-11-10 -> 11-30).
    swept = {key.partition("/")[0] for key in registered}
    for project in sorted(swept - set(clones)):
        problems.append(f"{project}: has sweep candidates but no clones entry")

    return LoopScope(
        projects=tuple(projects),
        repos=tuple(repos),
        clone_by_project=clones,
        registered=frozenset(registered),
        problems=tuple(problems),
    )


__all__ = ["LoopScope", "git_origin_url", "load_scope", "parse_github_remote"]
