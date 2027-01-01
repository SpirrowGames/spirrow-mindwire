"""The PR gate's bare repository copy of a reviewed repository, and the PR-head fetch.

T-naysayer-reads-the-repo-read-only, PR 1b (Bohr design msg-15850 item 1, amended msg-15853;
Einstein's go msg-15914). One bare repository per reviewed repository lives at
``<data_dir>/repo-read/<owner>/<repo>.git`` on the host the gate driver runs on. It is a full
``git clone --bare`` (not partial, not ``--mirror``), built in a temporary sibling directory and
renamed into place only once it checks out as a bare repository. Before each review only
``refs/pull/<n>/head`` is fetched, into ``refs/mindwire/pr/<n>``, and the fetched commit must be
exactly the head under review.

Every failure raises :class:`BareRepositoryError` carrying a short reason code; the caller falls
back to ``gather_failed`` and the review goes on. Nothing here carries a credential: the remote
URL is the plain ``https://github.com/<owner>/<repo>.git`` and git's own credential helper on
this host supplies the read credentials. Error messages carry the repository name, the reason
and git's exit code only, never git's output.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from spirrow_mindwire.naysayer.repo_read import run_bounded

#: Directory under ``<data_dir>`` that holds the bare repositories.
REPO_READ_DIRNAME = "repo-read"

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_SLUG_RE = re.compile(r"^([^/#]+)/([^/#]+)#([1-9][0-9]*)$")

#: ``run(args)`` -> completed process; ``args`` excludes the leading ``git``.
Git = Callable[[Sequence[str]], "subprocess.CompletedProcess[bytes]"]


class BareRepositoryError(Exception):
    """A step failed; ``reason`` is the code logged with the ``gather_failed`` fallback."""

    def __init__(self, reason: str, repo: str, exit_code: int | None = None) -> None:
        self.reason = reason
        self.repo = repo
        self.exit_code = exit_code
        tail = f" exit={exit_code}" if exit_code is not None else ""
        super().__init__(f"{repo}: {reason}{tail}")


@dataclass(frozen=True)
class PrRef:
    owner: str
    repo: str
    number: int

    @property
    def name(self) -> str:
        return f"{self.owner}/{self.repo}"


def parse_pr_slug(slug: str) -> PrRef:
    """``owner/repo#n`` as the driver passes it; a malformed slug raises ``bad_slug``."""
    m = _SLUG_RE.match(slug)
    if m is None or not _NAME_RE.match(m.group(1)) or not _NAME_RE.match(m.group(2)):
        raise BareRepositoryError("bad_slug", slug)
    if m.group(2) in {".", ".."} or m.group(2).endswith(".git"):
        raise BareRepositoryError("bad_slug", slug)
    return PrRef(m.group(1), m.group(2), int(m.group(3)))


def remote_url(ref: PrRef) -> str:
    """The origin URL: derived from the reviewed ``owner/repo``, never carrying a credential."""
    return f"https://github.com/{ref.owner}/{ref.repo}.git"


def bare_repository_dir(data_dir: Path, ref: PrRef) -> Path:
    return data_dir / REPO_READ_DIRNAME / ref.owner / f"{ref.repo}.git"


def default_git() -> Git:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_ASKPASS": "", "LC_ALL": "C"}

    def run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        # Bounded: a stalled transport is killed and surfaces as clone_failed / fetch_failed.
        return run_bounded(["git", *args], env)

    return run


def is_bare_repository(path: Path, git: Git) -> bool:
    """True only when git, aimed at ``path`` itself, exits 0 and prints the literal ``true``.

    Pinned by ``tests/test_naysayer_bare_repository.py::test_non_bare_repository_is_refused``.
    """
    out = git(["--git-dir", str(path), "rev-parse", "--is-bare-repository"])
    return out.returncode == 0 and out.stdout.strip() == b"true"


def _origin(path: Path, git: Git) -> str | None:
    out = git(["--git-dir", str(path), "config", "--get", "remote.origin.url"])
    if out.returncode != 0:
        return None
    return out.stdout.decode("utf-8", "replace").strip()


def ensure_bare_repository(data_dir: Path, ref: PrRef, git: Git) -> Path:
    """Return the checked bare repository for ``ref``, cloning it first if absent.

    An existing directory is reused only if it is a bare repository whose origin is
    :func:`remote_url` (``not_bare`` / ``origin_mismatch`` otherwise; no repair). A first clone
    goes to a uniquely named temporary sibling and is renamed into place only after it checks
    out as bare, so an interrupted clone never leaves a directory at the final path
    (``tests/test_naysayer_bare_repository.py::test_interrupted_clone_leaves_no_final_dir``).
    """
    dest = bare_repository_dir(data_dir, ref)
    url = remote_url(ref)
    if dest.exists():
        if not is_bare_repository(dest, git):
            raise BareRepositoryError("not_bare", ref.name)
        if _origin(dest, git) != url:
            raise BareRepositoryError("origin_mismatch", ref.name)
        return dest
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{ref.repo}.git.tmp-{uuid.uuid4().hex}"
    try:
        out = git(["clone", "--bare", "--quiet", "--", url, str(tmp)])
        if out.returncode != 0:
            raise BareRepositoryError("clone_failed", ref.name, out.returncode)
        if not is_bare_repository(tmp, git):
            raise BareRepositoryError("not_bare", ref.name)
        try:
            tmp.rename(dest)
        except OSError as exc:
            # Another review published it first: reuse theirs after the same checks.
            if dest.exists():
                return ensure_bare_repository(data_dir, ref, git)
            raise BareRepositoryError("publish_failed", ref.name) from exc
        return dest
    finally:
        # Best-effort: remove this invocation's own unpublished temporary copy. A removal that
        # fails (ignore_errors) leaves it behind; it never affects the published copy.
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


def fetch_pr_head(git_dir: Path, ref: PrRef, head: str, git: Git) -> None:
    """Fetch ``refs/pull/<n>/head`` into ``refs/mindwire/pr/<n>`` and require it to be ``head``.

    A failed fetch (a ref-lock collision included) is ``fetch_failed``; a fetched commit other
    than ``head`` is ``head_mismatch``
    (``tests/test_naysayer_bare_repository.py::test_head_mismatch_is_refused``).
    """
    if not _SHA_RE.match(head):
        raise BareRepositoryError("bad_head", ref.name)
    local = f"refs/mindwire/pr/{ref.number}"
    spec = f"+refs/pull/{ref.number}/head:{local}"
    out = git(["--git-dir", str(git_dir), "fetch", "--quiet", "--no-tags", "origin", spec])
    if out.returncode != 0:
        raise BareRepositoryError("fetch_failed", ref.name, out.returncode)
    got = git(["--git-dir", str(git_dir), "rev-parse", "--verify", "-q", f"{local}^{{commit}}"])
    if got.returncode != 0 or got.stdout.strip().decode("ascii", "replace") != head:
        raise BareRepositoryError("head_mismatch", ref.name)


def prepare_pr_head(data_dir: Path, slug: str, head: str, git: Git | None = None) -> Path:
    """The bare repository for ``slug`` with ``head`` fetched and verified; raises on failure."""
    run = git or default_git()
    ref = parse_pr_slug(slug)
    path = ensure_bare_repository(data_dir, ref, run)
    fetch_pr_head(path, ref, head, run)
    return path
