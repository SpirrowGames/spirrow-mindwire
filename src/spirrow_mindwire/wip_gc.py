"""Daily clean-up of WIP leftovers in the shared impl clones (``wip_gc``).

Thread ``spirrow-mindwire/T-unified-stop-watchdog`` (design msg-10652, criteria A-C approved by the
owner). The retreat / recover paths keep unfinished work so nothing is lost:

* ``clone_retreat`` commits it to ``wip/<thread_id>-<YYYYmmddTHHMMSSZ>`` and, when that is not
  possible, exports ``<state>/<repo>-discarded-<thread_id>-<ts>.patch`` plus ``.untracked.txt``;
* ``clone_recover --preserve`` keeps unpushed commits on ``wip/<branch>-<ts>`` or
  ``wip/detached-<sha8>-<ts>``;
* people leave ``git stash`` entries in the clones.

Nothing ever removed them. This module does, for each clone in ``sweep.json`` ``clones``.

An item is deletable when one of these holds:

* **A (content in main)** - ``git cherry <origin/main> <tip>`` prints no ``+`` line. The clone's own
  ``refs/remotes/origin/main`` is used; nothing is fetched. Unknown means false. Not for stashes.
* **B (thread resolved, PR done)** - the item's thread (from the ``clone-retreats.jsonl`` row, the
  name, or a ``T-...`` token in a stash message) is ``resolved`` in
  ``state/thread-references-cache.json`` for the clone's project, and no open PR in the repo has a
  head branch containing the thread id or a head sha equal to the item's sha. No cache entry, an
  unreadable cache or an unreadable PR listing makes B false.
* **C (30 days idle)** - the newest of the name stamp, the tip committer date, the stash date and
  the file mtime is more than 30 days old.

Always kept: a branch checked out in any worktree of the clone, an item whose sha is an open PR
head, and anything whose facts could not be read (fail closed; this includes every ref of a repo
whose open-PR listing failed).

Actions by ``MINDWIRE_WIP_GC`` (``off`` / ``shadow`` / ``on``; default and fallback ``shadow``):

* local ``refs/heads/wip/*`` - unless A holds, bundle first
  (``state/wip-exports/<repo>/<safe-name>-<sha8>.bundle`` through a temporary ``refs/wip-gc/*``
  ref, ``git bundle verify``, temporary ref removed); a failed bundle keeps the branch. Delete with
  ``git update-ref -d refs/heads/<name> <expected sha>`` so a ref that moved is not deleted.
* stash - bundle each entry, then drop from the highest index down, re-reading ``stash@{i}`` right
  before each drop; a mismatch stops the clone.
* ``*.patch`` / ``.untracked.txt`` - deleted when B or C holds (A does not apply; no export).
* ``origin`` ``wip/*`` and ``rescue/*`` - **never deleted** (remote ref deletion is Tier C,
  ADR-2026-05-23-07; see the P3 note in :mod:`spirrow_mindwire.preflight`). Evaluated with the
  same criteria from the clone's ``refs/remotes/origin/*`` and reported as ``remote_candidate``.

Every decision is one row in ``state/wip-gc.jsonl``. :func:`main` prints one JSON summary line; its
``notice`` is the one Discord message the wrapper sends for the run, or ``null``. The wrapper
(``deploy/run-conductor-scheduled.ps1``) runs this at most once per day.

Restore: ``git bundle list-heads <bundle>`` then
``git fetch <bundle> <listed ref>:refs/heads/<name>`` (for a stash entry:
``git fetch <bundle> <ref>`` and ``git stash store -m <message> FETCH_HEAD``).
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from .clone_guard import GitResult
from .repo_projects import parse_remote_url

ENV_MODE = "MINDWIRE_WIP_GC"
MODES = ("off", "shadow", "on")
DEFAULT_MODE = "shadow"

IDLE_DAYS = 30
# Stop starting new items after this many seconds; the wrapper's bound is 60 s.
RUN_BUDGET_S = 40.0
GIT_TIMEOUT_S = 20
GH_TIMEOUT_S = 30
# Bounds on the summary line and the Discord notice.
SUMMARY_LIST_CAP = 50
NOTICE_LINE_CAP = 10
NOTICE_CHAR_CAP = 1900

LOG_NAME = "wip-gc.jsonl"
EXPORT_DIR = "wip-exports"
CACHE_NAME = "thread-references-cache.json"
RETREATS_NAME = "clone-retreats.jsonl"
TEMP_REF_PREFIX = "refs/wip-gc/"
MAIN_REF = "refs/remotes/origin/main"

LOCAL_PREFIX = "refs/heads/wip/"
REMOTE_PREFIXES = ("refs/remotes/origin/wip/", "refs/remotes/origin/rescue/")

KIND_LOCAL = "local_branch"
KIND_STASH = "stash"
KIND_PATCH = "patch"
KIND_REMOTE = "remote_ref"
KIND_CLONE = "clone"

ACTION_KEPT = "kept"
ACTION_WOULD = "would_delete"
ACTION_DELETED = "deleted"
ACTION_REMOTE = "remote_candidate"
ACTION_ERROR = "error"

_STAMP_FMT = "%Y%m%dT%H%M%SZ"
_WIP_NAME = re.compile(r"^(?P<body>.+)-(?P<ts>\d{8}T\d{6}Z)$")
_RESCUE_NAME = re.compile(r"^(?P<thread>[^/]+)/(?P<ts>\d{8}T\d{6}Z)-[0-9a-fA-F]{8}/\d+$")
_PATCH_NAME = re.compile(r"^(?P<repo>.+?)-discarded-(?P<thread>.+)-(?P<ts>\d{8}T\d{6}Z)\.patch$")
_THREAD_TOKEN = re.compile(r"(?<![A-Za-z0-9])T-[A-Za-z0-9][A-Za-z0-9._-]*")

GitRun = Callable[[Path, Sequence[str]], GitResult]
# owner/repo -> [(head_ref_name, head_sha)], or None when the listing failed.
PrLister = Callable[[str], list[tuple[str, str]] | None]


def safe_name(text: str) -> str:
    """The same mangling ``clone_retreat._safe`` applies to names it puts in paths."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-") or "unknown"


def mode_from_env(env: Mapping[str, str] | None = None) -> str:
    value = (os.environ if env is None else env).get(ENV_MODE, "").strip().lower()
    return value if value in MODES else DEFAULT_MODE


def _subprocess_git(repo_dir: Path, args: Sequence[str]) -> GitResult:
    env = dict(os.environ)
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_EDITOR"] = "true"
    proc = subprocess.run(
        ["git", "-C", str(repo_dir), *args],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=GIT_TIMEOUT_S,
        env=env,
    )
    return GitResult(proc.returncode, proc.stdout or "", proc.stderr or "")


def gh_list_open_prs(slug: str) -> list[tuple[str, str]] | None:
    """One ``gh pr list`` for ``slug``; ``None`` on any failure (callers fail closed)."""
    try:
        proc = subprocess.run(
            [
                "gh",
                "pr",
                "list",
                "-R",
                slug,
                "--state",
                "open",
                "--json",
                "headRefName,headRefOid",
                "--limit",
                "500",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=GH_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout or "")
    except ValueError:
        return None
    if not isinstance(rows, list):
        return None
    out: list[tuple[str, str]] = []
    for row in rows:
        if not isinstance(row, dict):
            return None
        name, oid = row.get("headRefName"), row.get("headRefOid")
        if not isinstance(name, str) or not isinstance(oid, str):
            return None
        out.append((name, oid))
    return out


def _parse_stamp(text: str | None) -> datetime | None:
    if not text:
        return None
    try:
        return datetime.strptime(text, _STAMP_FMT).replace(tzinfo=UTC)
    except ValueError:
        return None


def _from_epoch(text: str) -> datetime | None:
    try:
        return datetime.fromtimestamp(int(text.strip()), UTC)
    except (ValueError, OverflowError, OSError):
        return None


def wip_name_facts(name: str) -> tuple[str | None, datetime | None]:
    """``(thread_id, stamp)`` from a ``wip/`` branch name without its ``wip/`` prefix.

    ``<thread_id>-<ts>`` (retreat) and ``<branch>-<ts>`` (recover) give the last path segment when
    it starts with ``T-``; ``detached-<sha8>-<ts>`` gives no thread."""
    m = _WIP_NAME.match(name)
    if m is None:
        return None, None
    body = m.group("body")
    last = body.rsplit("/", 1)[-1]
    thread = last if last.startswith("T-") else None
    return thread, _parse_stamp(m.group("ts"))


def rescue_name_facts(name: str) -> tuple[str | None, datetime | None]:
    """``rescue/<thread-id>/<ts-hex8>/<NN>`` without the ``rescue/`` prefix."""
    m = _RESCUE_NAME.match(name)
    if m is None:
        return None, None
    return m.group("thread"), _parse_stamp(m.group("ts"))


def stash_thread(message: str) -> str | None:
    m = _THREAD_TOKEN.search(message)
    return m.group(0).rstrip("._-") if m else None


def _norm_path(text: str) -> str:
    return os.path.normcase(os.path.normpath(text.replace("\\", "/")))


# -- facts that do not come from git --------------------------------------------------------------


class ThreadStatuses:
    """``state/thread-references-cache.json``, shaped
    ``{project: {thread_id: {"key": "<status>|<last_msg_id>"}}}``.

    ``error`` is set when the file could not be read; every lookup then answers ``None``."""

    def __init__(self, path: Path) -> None:
        self.error: str | None = None
        self._data: dict[str, Any] = {}
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            self.error = f"{CACHE_NAME}: {exc}"
            return
        if not isinstance(data, dict):
            self.error = f"{CACHE_NAME}: root is not an object"
            return
        self._data = data

    def status(self, project: str | None, thread_id: str | None) -> str | None:
        if self.error is not None or not project or not thread_id:
            return None
        threads = self._data.get(project)
        if not isinstance(threads, dict):
            return None
        entry = threads.get(thread_id)
        if not isinstance(entry, dict):
            return None
        key = entry.get("key")
        if not isinstance(key, str) or "|" not in key:
            return None
        return key.split("|", 1)[0]


@dataclass(frozen=True)
class RetreatRow:
    thread_id: str
    repo_dir: str
    names: frozenset[str]
    sha: str | None


def load_retreat_rows(path: Path) -> list[RetreatRow]:
    """The ``retreat`` rows of ``clone-retreats.jsonl`` that name a ref or a sha. Unreadable lines
    are skipped: a row is only a better source for the thread id than the ref name."""
    rows: list[RetreatRow] = []
    try:
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except OSError:
        return rows
    for line in lines:
        try:
            row = json.loads(line)
        except ValueError:
            continue
        if not isinstance(row, dict) or row.get("kind") != "retreat":
            continue
        thread = row.get("thread_id")
        if not isinstance(thread, str) or not thread:
            continue
        names = frozenset(
            v.removeprefix("refs/heads/")
            for v in (row.get("preserved_ref"), row.get("branch"))
            if isinstance(v, str) and v
        )
        sha = row.get("preserved_sha")
        rows.append(
            RetreatRow(
                thread_id=thread,
                repo_dir=_norm_path(str(row.get("repo_dir") or "")),
                names=names,
                sha=sha if isinstance(sha, str) and sha else None,
            )
        )
    return rows


# -- decisions ------------------------------------------------------------------------------------


@dataclass
class Decision:
    kind: str
    repo: str
    ref: str
    sha: str | None = None
    project: str | None = None
    thread_id: str | None = None
    criteria: list[str] = field(default_factory=list)
    action: str = ACTION_KEPT
    export: str | None = None
    reason: str = ""

    def row(self, at: str, mode: str) -> dict[str, Any]:
        return {
            "at": at,
            "mode": mode,
            "kind": self.kind,
            "repo": self.repo,
            "ref": self.ref,
            "sha": self.sha,
            "project": self.project,
            "thread_id": self.thread_id,
            "criteria": list(self.criteria),
            "action": self.action,
            "export": self.export,
            "reason": self.reason,
        }

    def brief(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "repo": self.repo,
            "ref": self.ref,
            "sha": self.sha[:8] if self.sha else None,
            "criteria": list(self.criteria),
            "export": self.export,
        }


@dataclass
class _CloneFacts:
    repo: str
    project: str
    path: Path
    main_sha: str | None
    checked_out: frozenset[str] | None
    slug: str | None
    pr_heads: list[tuple[str, str]] | None
    pr_error: str | None


class WipGc:
    def __init__(
        self,
        *,
        clones: Mapping[str, Path],
        state_dir: Path,
        mode: str,
        git: GitRun = _subprocess_git,
        list_prs: PrLister = gh_list_open_prs,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
        clock: Callable[[], float] = time.monotonic,
        budget_s: float = RUN_BUDGET_S,
        idle_days: int = IDLE_DAYS,
    ) -> None:
        self._clones = dict(clones)
        self._state = state_dir
        self._mode = mode if mode in MODES else DEFAULT_MODE
        self._git = git
        self._list_prs = list_prs
        self._now = now()
        self._at = self._now.isoformat()
        self._clock = clock
        self._started = clock()
        self._budget_s = budget_s
        self._idle = timedelta(days=idle_days)
        self._statuses = ThreadStatuses(state_dir / CACHE_NAME)
        self._retreats = load_retreat_rows(state_dir / RETREATS_NAME)
        self._pr_cache: dict[str, tuple[list[tuple[str, str]] | None, str | None]] = {}
        self.decisions: list[Decision] = []
        self.budget_exhausted = False

    # -- small helpers ----------------------------------------------------------------------------

    def _run(self, repo: Path, args: Sequence[str]) -> GitResult | None:
        try:
            return self._git(repo, args)
        except (OSError, subprocess.TimeoutExpired):
            return None

    def _ok(self, repo: Path, args: Sequence[str]) -> str | None:
        """stdout of a successful git call, else ``None``."""
        res = self._run(repo, args)
        if res is None or res.returncode != 0:
            return None
        return res.stdout

    def _over_budget(self) -> bool:
        if self._clock() - self._started > self._budget_s:
            self.budget_exhausted = True
        return self.budget_exhausted

    def _idle_enough(self, times: Iterable[datetime | None]) -> bool:
        known = [t for t in times if t is not None]
        return bool(known) and self._now - max(known) > self._idle

    def _prs(self, slug: str | None) -> tuple[list[tuple[str, str]] | None, str | None]:
        if slug is None:
            return None, "origin is not a GitHub remote"
        key = slug.casefold()
        if key not in self._pr_cache:
            try:
                heads = self._list_prs(slug)
            except Exception as exc:  # an injected lister must not sink the run
                heads = None
                err: str | None = f"open PR listing failed: {exc}"
            else:
                err = None if heads is not None else "open PR listing failed"
            self._pr_cache[key] = (heads, err)
        return self._pr_cache[key]

    def _thread_for(self, facts: _CloneFacts, name: str, sha: str | None) -> str | None:
        here = _norm_path(str(facts.path))
        for row in reversed(self._retreats):
            if row.repo_dir and row.repo_dir != here:
                continue
            if name in row.names or (sha is not None and row.sha == sha):
                return row.thread_id
        return None

    def _criterion_b(
        self,
        project: str | None,
        thread: str | None,
        sha: str | None,
        pr_heads: list[tuple[str, str]] | None,
    ) -> bool:
        if thread is None or pr_heads is None:
            return False
        if self._statuses.status(project, thread) != "resolved":
            return False
        return not any(thread in head or (sha is not None and oid == sha) for head, oid in pr_heads)

    def _criterion_a(self, facts: _CloneFacts, sha: str) -> bool:
        if facts.main_sha is None:
            return False
        out = self._ok(facts.path, ["cherry", facts.main_sha, sha])
        if out is None:
            return False
        return not any(line.startswith("+") for line in out.splitlines())

    def _checked_out(self, repo: Path) -> frozenset[str] | None:
        out = self._ok(repo, ["worktree", "list", "--porcelain"])
        if out is None:
            return None
        return frozenset(
            line[len("branch ") :].strip()
            for line in out.splitlines()
            if line.startswith("branch ")
        )

    def _bundle(self, facts: _CloneFacts, name: str, sha: str) -> tuple[str | None, str]:
        """Write and verify ``state/wip-exports/<repo>/<safe-name>-<sha8>.bundle``."""
        stem = f"{safe_name(name)}-{sha[:8]}"
        target = self._state / EXPORT_DIR / facts.repo / f"{stem}.bundle"
        temp_ref = f"{TEMP_REF_PREFIX}{stem}"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return None, f"export dir: {exc}"
        if self._ok(facts.path, ["update-ref", temp_ref, sha]) is None:
            return None, f"could not create {temp_ref}"
        try:
            args = ["bundle", "create", str(target), temp_ref]
            if facts.main_sha is not None:
                args += ["--not", facts.main_sha]
            if self._ok(facts.path, args) is None:
                return None, "git bundle create failed"
            if self._ok(facts.path, ["bundle", "verify", str(target)]) is None:
                return None, "git bundle verify failed"
        finally:
            self._run(facts.path, ["update-ref", "-d", temp_ref])
        return str(target), ""

    # -- per clone --------------------------------------------------------------------------------

    def _clone_facts(self, project: str, path: Path) -> _CloneFacts | None:
        repo = safe_name(path.name)
        if self._ok(path, ["rev-parse", "--absolute-git-dir"]) is None:
            self.decisions.append(
                Decision(
                    KIND_CLONE,
                    repo,
                    str(path),
                    project=project,
                    action=ACTION_ERROR,
                    reason="not a readable git repository",
                )
            )
            return None
        main = self._ok(path, ["rev-parse", "--verify", "-q", f"{MAIN_REF}^{{commit}}"])
        url = self._ok(path, ["remote", "get-url", "origin"])
        parsed = parse_remote_url(url) if url else None
        slug = f"{parsed[0]}/{parsed[1]}" if parsed else None
        return _CloneFacts(
            repo=repo,
            project=project,
            path=path,
            main_sha=main.strip() if main else None,
            checked_out=self._checked_out(path),
            slug=slug,
            pr_heads=None,
            pr_error=None,
        )

    def _list_refs(
        self, facts: _CloneFacts, prefixes: Sequence[str]
    ) -> list[tuple[str, str, str]] | None:
        out = self._ok(
            facts.path,
            [
                "for-each-ref",
                "--format=%(refname)%09%(objectname)%09%(committerdate:unix)",
                *prefixes,
            ],
        )
        if out is None:
            return None
        refs: list[tuple[str, str, str]] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) == 3:
                refs.append((parts[0], parts[1], parts[2]))
        return refs

    def _list_stash(self, facts: _CloneFacts) -> list[tuple[int, str, str, str]] | None:
        out = self._ok(facts.path, ["stash", "list", "--format=%gd%x09%H%x09%ct%x09%gs"])
        if out is None:
            return None
        entries: list[tuple[int, str, str, str]] = []
        for line in out.splitlines():
            parts = line.split("\t", 3)
            if len(parts) != 4:
                return None
            m = re.fullmatch(r"stash@\{(\d+)\}", parts[0])
            if m is None:
                return None
            entries.append((int(m.group(1)), parts[1], parts[2], parts[3]))
        return entries

    def _keep_reason(self, facts: _CloneFacts, sha: str) -> str | None:
        if facts.pr_heads is None:
            return f"open PR heads unknown ({facts.pr_error}); kept (fail closed)"
        if any(oid == sha for _, oid in facts.pr_heads):
            return "sha is an open PR head"
        return None

    def _run_clone(self, project: str, path: Path) -> None:
        facts = self._clone_facts(project, path)
        if facts is None:
            return
        local = self._list_refs(facts, [LOCAL_PREFIX.rstrip("/")])
        remote = self._list_refs(facts, [p.rstrip("/") for p in REMOTE_PREFIXES])
        stash = self._list_stash(facts)
        for label, got in (("local wip refs", local), ("remote refs", remote), ("stash", stash)):
            if got is None:
                self.decisions.append(
                    Decision(
                        KIND_CLONE,
                        facts.repo,
                        str(path),
                        project=project,
                        action=ACTION_ERROR,
                        reason=f"could not list {label}; kept (fail closed)",
                    )
                )
        if not (local or remote or stash):
            return
        facts.pr_heads, facts.pr_error = self._prs(facts.slug)
        for ref, sha, ct in local or []:
            if self._over_budget():
                break
            self._local(facts, ref, sha, ct)
        for ref, sha, ct in remote or []:
            if self._over_budget():
                break
            self._remote(facts, ref, sha, ct)
        if stash and not self._over_budget():
            self._stashes(facts, stash)

    def _local(self, facts: _CloneFacts, ref: str, sha: str, ct: str) -> None:
        name = ref.removeprefix("refs/heads/")
        name_thread, stamp = wip_name_facts(name.removeprefix("wip/"))
        thread = self._thread_for(facts, name, sha) or name_thread
        d = Decision(KIND_LOCAL, facts.repo, ref, sha, facts.project, thread)
        self.decisions.append(d)
        if facts.checked_out is None:
            d.reason = "checked-out branches unreadable; kept (fail closed)"
            return
        if ref in facts.checked_out:
            d.reason = "checked out"
            return
        keep = self._keep_reason(facts, sha)
        if keep is not None:
            d.reason = keep
            return
        a = self._criterion_a(facts, sha)
        if a:
            d.criteria.append("A")
        if self._criterion_b(facts.project, thread, sha, facts.pr_heads):
            d.criteria.append("B")
        if self._idle_enough([stamp, _from_epoch(ct)]):
            d.criteria.append("C")
        if not d.criteria:
            d.reason = "no criterion holds"
            return
        if self._mode != "on":
            d.action, d.reason = ACTION_WOULD, "shadow"
            return
        if not a:
            export, why = self._bundle(facts, name, sha)
            if export is None:
                d.action, d.reason = ACTION_ERROR, f"{why}; kept"
                return
            d.export = export
        now_out = self._checked_out(facts.path)
        if now_out is None or ref in now_out:
            d.action, d.reason = (
                ACTION_ERROR,
                "checked out (or unreadable) right before delete; kept",
            )
            return
        if self._ok(facts.path, ["update-ref", "-d", ref, sha]) is None:
            d.action, d.reason = ACTION_ERROR, "update-ref -d refused (ref moved?); kept"
            return
        d.action, d.reason = ACTION_DELETED, "deleted"

    def _remote(self, facts: _CloneFacts, ref: str, sha: str, ct: str) -> None:
        name = ref.removeprefix("refs/remotes/origin/")
        if name.startswith("rescue/"):
            thread, stamp = rescue_name_facts(name.removeprefix("rescue/"))
        else:
            thread, stamp = wip_name_facts(name.removeprefix("wip/"))
        thread = self._thread_for(facts, name, sha) or thread
        d = Decision(KIND_REMOTE, facts.repo, ref, sha, facts.project, thread)
        self.decisions.append(d)
        keep = self._keep_reason(facts, sha)
        if keep is not None:
            d.reason = keep
            return
        if self._criterion_a(facts, sha):
            d.criteria.append("A")
        if self._criterion_b(facts.project, thread, sha, facts.pr_heads):
            d.criteria.append("B")
        if self._idle_enough([stamp, _from_epoch(ct)]):
            d.criteria.append("C")
        if not d.criteria:
            d.reason = "no criterion holds"
            return
        d.action, d.reason = ACTION_REMOTE, "origin refs are never deleted (Tier C); report only"

    def _stashes(self, facts: _CloneFacts, entries: list[tuple[int, str, str, str]]) -> None:
        todo: list[tuple[int, str, Decision]] = []
        for index, sha, ct, message in entries:
            thread = stash_thread(message)
            d = Decision(KIND_STASH, facts.repo, f"stash@{{{index}}}", sha, facts.project, thread)
            self.decisions.append(d)
            keep = self._keep_reason(facts, sha)
            if keep is not None:
                d.reason = keep
                continue
            if self._criterion_b(facts.project, thread, sha, facts.pr_heads):
                d.criteria.append("B")
            if self._idle_enough([_from_epoch(ct)]):
                d.criteria.append("C")
            if not d.criteria:
                d.reason = "no criterion holds"
                continue
            if self._mode != "on":
                d.action, d.reason = ACTION_WOULD, "shadow"
                continue
            todo.append((index, sha, d))
        stopped = False
        for index, sha, d in sorted(todo, key=lambda t: t[0], reverse=True):
            if stopped or self._over_budget():
                d.reason = "not reached (stopped or out of budget); kept"
                continue
            export, why = self._bundle(facts, "stash", sha)
            if export is None:
                d.action, d.reason = ACTION_ERROR, f"{why}; kept"
                continue
            d.export = export
            current = self._ok(facts.path, ["rev-parse", "-q", "--verify", f"stash@{{{index}}}"])
            if current is None or current.strip() != sha:
                d.action, d.reason = ACTION_ERROR, "stash moved before drop; clone stopped"
                stopped = True
                continue
            if self._ok(facts.path, ["stash", "drop", "-q", f"stash@{{{index}}}"]) is None:
                d.action, d.reason = ACTION_ERROR, "git stash drop failed; clone stopped"
                stopped = True
                continue
            d.action, d.reason = ACTION_DELETED, "dropped"

    # -- patches ----------------------------------------------------------------------------------

    def _patches(self) -> None:
        by_repo: dict[str, tuple[str, Path]] = {
            safe_name(path.name): (project, path) for project, path in self._clones.items()
        }
        try:
            patches = sorted(self._state.glob("*-discarded-*.patch"))
        except OSError as exc:
            self.decisions.append(
                Decision(KIND_PATCH, "-", str(self._state), action=ACTION_ERROR, reason=f"{exc}")
            )
            return
        for patch in patches:
            if self._over_budget():
                break
            m = _PATCH_NAME.match(patch.name)
            if m is None:
                continue
            repo, thread = m.group("repo"), m.group("thread")
            listed = patch.with_name(patch.name[: -len(".patch")] + ".untracked.txt")
            d = Decision(KIND_PATCH, repo, str(patch), thread_id=thread)
            self.decisions.append(d)
            mapping = by_repo.get(repo)
            project = mapping[0] if mapping else None
            d.project = project
            heads: list[tuple[str, str]] | None = None
            if mapping is not None:
                url = self._ok(mapping[1], ["remote", "get-url", "origin"])
                parsed = parse_remote_url(url) if url else None
                heads, _ = self._prs(f"{parsed[0]}/{parsed[1]}" if parsed else None)
            try:
                mtimes = [
                    datetime.fromtimestamp(p.stat().st_mtime, UTC)
                    for p in (patch, listed)
                    if p.exists()
                ]
            except OSError as exc:
                d.action, d.reason = ACTION_ERROR, f"stat failed: {exc}; kept"
                continue
            if self._criterion_b(project, thread, None, heads):
                d.criteria.append("B")
            if self._idle_enough([_parse_stamp(m.group("ts")), *mtimes]):
                d.criteria.append("C")
            if not d.criteria:
                d.reason = "no criterion holds"
                continue
            if self._mode != "on":
                d.action, d.reason = ACTION_WOULD, "shadow"
                continue
            try:
                patch.unlink()
                if listed.exists():
                    listed.unlink()
            except OSError as exc:
                d.action, d.reason = ACTION_ERROR, f"delete failed: {exc}"
                continue
            d.action, d.reason = ACTION_DELETED, "deleted"

    # -- entry ------------------------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        if self._mode == "off":
            return self.summary()
        for project, path in self._clones.items():
            if self._over_budget():
                break
            try:
                self._run_clone(project, path)
            except Exception as exc:  # one clone must never sink the others
                self.decisions.append(
                    Decision(
                        KIND_CLONE,
                        safe_name(path.name),
                        str(path),
                        project=project,
                        action=ACTION_ERROR,
                        reason=f"unexpected: {exc}",
                    )
                )
        if not self._over_budget():
            self._patches()
        self._write_log()
        return self.summary()

    def _write_log(self) -> None:
        if not self.decisions:
            return
        try:
            self._state.mkdir(parents=True, exist_ok=True)
            with (self._state / LOG_NAME).open("a", encoding="utf-8", newline="\n") as fh:
                for d in self.decisions:
                    fh.write(
                        json.dumps(d.row(self._at, self._mode), ensure_ascii=True, sort_keys=True)
                    )
                    fh.write("\n")
        except OSError as exc:
            print(f"wip_gc: could not append {LOG_NAME}: {exc}", file=sys.stderr)

    def _by_action(self, action: str) -> list[Decision]:
        return [d for d in self.decisions if d.action == action]

    def summary(self) -> dict[str, Any]:
        deleted = self._by_action(ACTION_DELETED)
        would = self._by_action(ACTION_WOULD)
        remote = self._by_action(ACTION_REMOTE)
        return {
            "kind": "wip_gc",
            "at": self._at,
            "mode": self._mode,
            "clones": len(self._clones),
            "items": len([d for d in self.decisions if d.kind != KIND_CLONE]),
            "kept": len(self._by_action(ACTION_KEPT)),
            "would_delete": len(would),
            "deleted": len(deleted),
            "remote_candidates": len(remote),
            "errors": len(self._by_action(ACTION_ERROR)),
            "cache_error": self._statuses.error,
            "budget_exhausted": self.budget_exhausted,
            "seconds": round(self._clock() - self._started, 1),
            "deleted_list": [d.brief() for d in deleted[:SUMMARY_LIST_CAP]],
            "would_delete_list": [d.brief() for d in would[:SUMMARY_LIST_CAP]],
            "remote_candidate_list": [d.brief() for d in remote[:SUMMARY_LIST_CAP]],
            "notice": self.notice(),
        }

    def notice(self) -> str | None:
        """The run's one Discord message: when something was deleted (mode ``on``) or an origin
        ref is a candidate. ``None`` otherwise: shadow stays quiet unless origin needs a person."""
        deleted = self._by_action(ACTION_DELETED) if self._mode == "on" else []
        remote = self._by_action(ACTION_REMOTE)
        if not deleted and not remote:
            return None
        exported = sum(1 for d in deleted if d.export)
        head = (
            f"wip-gc ({self._mode}): 削除 {len(deleted)} 件 (うち bundle 保存 {exported} 件)・"
            f"origin の候補 {len(remote)} 件 (origin の wip/rescue は自動では消さない)"
        )
        lines = [head]
        shown = [*deleted, *remote]
        for d in shown[:NOTICE_LINE_CAP]:
            tag = "削除" if d.action == ACTION_DELETED else "origin 候補"
            lines.append(f"- {tag} {d.repo} {d.ref} [{'/'.join(d.criteria)}]")
        if len(shown) > NOTICE_LINE_CAP:
            lines.append(f"- 他 {len(shown) - NOTICE_LINE_CAP} 件 (state/{LOG_NAME})")
        lines.append("復元手順: docs/deploy.md の WIP leftover cleanup")
        text = "\n".join(lines)
        return text if len(text) <= NOTICE_CHAR_CAP else text[: NOTICE_CHAR_CAP - 1] + "…"


# -- CLI ------------------------------------------------------------------------------------------


def load_clones(sweep_config: Path) -> dict[str, Path]:
    data = json.loads(sweep_config.read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict):
        raise ValueError("sweep.json must be an object")
    clones = data.get("clones")
    if not isinstance(clones, dict):
        return {}
    return {str(k): Path(v) for k, v in clones.items() if isinstance(v, str) and v}


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Clean up WIP leftovers (wip/* branches, stashes, discarded patches) in the "
        f"impl clones. Mode from {ENV_MODE}=off|shadow|on (default shadow)."
    )
    parser.add_argument("--sweep-config", required=True, help="sweep.json path (its `clones`)")
    parser.add_argument("--state-dir", required=True, help="<data_dir>/state")
    parser.add_argument("--mode", choices=MODES, help=f"override {ENV_MODE}")
    args = parser.parse_args(argv)
    try:
        clones = load_clones(Path(args.sweep_config))
    except (OSError, ValueError) as exc:
        print(json.dumps({"kind": "wip_gc", "error": f"sweep config: {exc}", "notice": None}))
        return 2
    gc = WipGc(clones=clones, state_dir=Path(args.state_dir), mode=args.mode or mode_from_env())
    print(json.dumps(gc.run(), ensure_ascii=True, sort_keys=True))
    return 0
