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

* **A (content in main)** - ``git cherry <origin/main> <tip>`` prints no ``+`` line **and**
  ``<origin/main>..<tip>`` holds no merge commit (``git cherry`` skips merges, so a merge carrying
  its own conflict-resolution edits would otherwise pass; PR #647 gate objection 1). The clone's own
  ``refs/remotes/origin/main`` is used; nothing is fetched. Unknown means false. Not for stashes.
* **B (thread resolved, PR done)** - the item's thread (from the ``clone-retreats.jsonl`` row, the
  name, or a ``T-...`` token in a stash message) is ``resolved`` in
  ``state/thread-references-cache.json`` for the clone's project, and no open PR in the repo has a
  head branch containing the thread id or a head sha equal to the item's sha. No cache entry, an
  unreadable cache or an unreadable PR listing makes B false.
* **C (30 days idle)** - the newest of the name stamp, the tip committer date, the stash date and
  the file mtime is more than 30 days old.

Always kept: a branch checked out in any worktree of the clone, an item whose sha is an open PR
head, and anything whose facts could not be read (fail closed). This includes every ref and stash
of a repo whose open-PR listing failed or came back at the listing limit (it may be truncated).

Actions by ``MINDWIRE_WIP_GC`` (``off`` / ``shadow`` / ``on``; default and fallback ``shadow``):

* local ``refs/heads/wip/*`` and stash entries - **always** bundled first, whatever criterion
  holds. The one exception is a branch tip that is an ancestor of origin/main: its exact commits
  are already there, and its bundle would be empty. The export is
  ``state/wip-exports/<clone-id>/<safe-name>-<full sha>.bundle``, made through a temporary
  ``refs/wip-gc/*`` ref and a temporary file, checked with ``git bundle verify`` and
  ``list-heads``, then moved into place without ever replacing a file. ``<clone-id>`` is the
  sweep.json key plus a hash of the clone's full path. An existing target is reused only when it
  lists exactly the expected sha; otherwise the item is kept. A failed bundle keeps the item.
* local branch delete: ``git update-ref -d refs/heads/<name> <expected sha>``, so a ref that moved
  is not deleted.
* stash: drop from the highest index down, re-reading ``stash@{i}`` right before each drop; a
  mismatch stops the clone.
* ``*.patch`` / ``.untracked.txt`` - deleted when B or C holds (A does not apply; no export).
* ``origin`` ``wip/*`` and ``rescue/*`` - **never deleted** (remote ref deletion is Tier C,
  ADR-2026-05-23-07; see the P3 note in :mod:`spirrow_mindwire.preflight`). Evaluated with the
  same criteria from the clone's ``refs/remotes/origin/*`` and reported as ``remote_candidate``.

Audit: every decision is one row in ``state/wip-gc.jsonl``, appended (flush + fsync) the moment it
is decided; a destructive action also gets an ``intent`` row right before it runs, and its final
row right after. Every git / gh call is bounded by the time left before :data:`RUN_DEADLINE_S`, so
the run ends by itself well before the wrapper's 60 s kill (PR #647 gate objection 4).

:func:`main` prints one JSON summary line; its ``notice`` is the one Discord message the wrapper
sends for the run, or ``null``. The wrapper (``deploy/run-conductor-scheduled.ps1``) runs this at
most once per day.

Restore: ``git bundle list-heads <bundle>`` then
``git fetch <bundle> <listed ref>:refs/heads/<name>`` (for a stash entry:
``git fetch <bundle> <ref>`` and ``git stash store -m <message> FETCH_HEAD``).
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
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
# The run ends by itself this many seconds after it starts. The wrapper kills it at 60 s; the gap
# covers uv's start-up and the summary (PR #647 gate objection 4).
RUN_DEADLINE_S = 45.0
# No new item starts with less time than this left: one item is a few bounded git calls.
ITEM_MIN_S = 8.0
# No subprocess starts with less time than this left.
CALL_MIN_S = 1.0
GIT_TIMEOUT_S = 20.0
GH_TIMEOUT_S = 30.0
# A listing that comes back with this many rows may be truncated: treated as unknown.
PR_LIST_LIMIT = 1000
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

LOCAL_PREFIX = "refs/heads/wip"
REMOTE_PREFIXES = ("refs/remotes/origin/wip", "refs/remotes/origin/rescue")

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
ACTION_INTENT = "intent"  # log-only: written right before a destructive step
# log-only: one row for the items a loop did not reach when time ran out (never one row each)
ACTION_NOT_REACHED = "not_reached"

_STAMP_FMT = "%Y%m%dT%H%M%SZ"
_WIP_NAME = re.compile(r"^(?P<body>.+)-(?P<ts>\d{8}T\d{6}Z)$")
_RESCUE_NAME = re.compile(r"^(?P<thread>[^/]+)/(?P<ts>\d{8}T\d{6}Z)-[0-9a-fA-F]{8}/\d+$")
_PATCH_NAME = re.compile(r"^(?P<repo>.+?)-discarded-(?P<thread>.+)-(?P<ts>\d{8}T\d{6}Z)\.patch$")
_THREAD_TOKEN = re.compile(r"(?<![A-Za-z0-9])T-[A-Za-z0-9][A-Za-z0-9._-]*")

# (repo, argv, timeout seconds) -> result. A timeout raises subprocess.TimeoutExpired.
GitRun = Callable[[Path, Sequence[str], float], GitResult]
# (owner/repo, timeout seconds) -> [(head_ref_name, head_sha)], or None when the listing failed or
# may be incomplete.
PrLister = Callable[[str, float], list[tuple[str, str]] | None]


def safe_name(text: str) -> str:
    """The same mangling ``clone_retreat._safe`` applies to names it puts in paths."""
    return re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-") or "unknown"


def mode_from_env(env: Mapping[str, str] | None = None) -> str:
    value = (os.environ if env is None else env).get(ENV_MODE, "").strip().lower()
    return value if value in MODES else DEFAULT_MODE


def _norm_path(text: str) -> str:
    return os.path.normcase(os.path.normpath(text.replace("\\", "/")))


def clone_id(project: str, path: Path) -> str:
    """The export directory of one clone: its sweep.json key plus a hash of its full path, so two
    clones that share a basename never share exports (PR #647 gate objection 3)."""
    digest = hashlib.sha256(_norm_path(str(path)).encode("utf-8")).hexdigest()[:12]
    return f"{safe_name(project)}-{digest}"


def _subprocess_git(repo_dir: Path, args: Sequence[str], timeout: float) -> GitResult:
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
        timeout=timeout,
        env=env,
    )
    return GitResult(proc.returncode, proc.stdout or "", proc.stderr or "")


def gh_list_open_prs(slug: str, timeout: float = GH_TIMEOUT_S) -> list[tuple[str, str]] | None:
    """One ``gh pr list`` for ``slug``. ``None`` on any failure, and when the listing reaches
    :data:`PR_LIST_LIMIT` rows, because it may then be truncated (PR #647 gate objection 2)."""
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
                str(PR_LIST_LIMIT),
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    try:
        rows = json.loads(proc.stdout or "")
    except ValueError:
        return None
    if not isinstance(rows, list) or len(rows) >= PR_LIST_LIMIT:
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

    def row(self, at: str, mode: str, action: str | None = None) -> dict[str, Any]:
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
            "action": action or self.action,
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
    export_id: str
    main_sha: str | None
    checked_out: frozenset[str] | None
    slug: str | None
    pr_heads: list[tuple[str, str]] | None = None
    pr_error: str | None = None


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
        deadline_s: float = RUN_DEADLINE_S,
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
        self._deadline = self._started + deadline_s
        self._idle = timedelta(days=idle_days)
        self._statuses = ThreadStatuses(state_dir / CACHE_NAME)
        self._retreats = load_retreat_rows(state_dir / RETREATS_NAME)
        self._pr_cache: dict[str, tuple[list[tuple[str, str]] | None, str | None]] = {}
        self.decisions: list[Decision] = []
        self.budget_exhausted = False
        self.log_errors = 0
        self.not_reached = 0
        self.clones_not_visited = 0
        self.patches_skipped = False

    # -- time -------------------------------------------------------------------------------------

    def _remaining(self) -> float:
        return self._deadline - self._clock()

    def _no_time_for_item(self) -> bool:
        if self._remaining() < ITEM_MIN_S:
            self.budget_exhausted = True
        return self.budget_exhausted

    # -- audit ------------------------------------------------------------------------------------

    def _append(self, row: dict[str, Any]) -> bool:
        """Append one row to ``wip-gc.jsonl`` and fsync it. ``False`` when it could not."""
        try:
            self._state.mkdir(parents=True, exist_ok=True)
            with (self._state / LOG_NAME).open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(row, ensure_ascii=True, sort_keys=True) + "\n")
                fh.flush()
                os.fsync(fh.fileno())
        except OSError as exc:
            self.log_errors += 1
            print(f"wip_gc: could not append {LOG_NAME}: {exc}", file=sys.stderr)
            return False
        return True

    def _record(self, d: Decision) -> None:
        """The decision is final: keep it for the summary and put it on disk now."""
        self.decisions.append(d)
        self._append(d.row(self._at, self._mode))

    def _not_reached(
        self, repo: str, where: str, count: int, what: str, *, items: bool = True
    ) -> None:
        """Out of time (or stopped): ONE row for the ``count`` items not walked, never one row per
        item, so the run ends whatever the number of items (PR #647 gate round 2)."""
        if count <= 0:
            return
        if items:
            self.not_reached += count
        self._append(
            Decision(
                KIND_CLONE,
                repo,
                where,
                action=ACTION_NOT_REACHED,
                reason=f"not_reached: {count} {what}",
            ).row(self._at, self._mode)
        )

    def _intent(self, d: Decision) -> bool:
        """The row written right before a destructive step. No row, no step (fail closed)."""
        return self._append(d.row(self._at, self._mode, ACTION_INTENT))

    # -- git --------------------------------------------------------------------------------------

    def _run(self, repo: Path, args: Sequence[str]) -> GitResult | None:
        left = self._remaining()
        if left < CALL_MIN_S:
            self.budget_exhausted = True
            return None
        try:
            return self._git(repo, args, min(GIT_TIMEOUT_S, left))
        except (OSError, subprocess.TimeoutExpired):
            return None

    def _ok(self, repo: Path, args: Sequence[str]) -> str | None:
        """stdout of a successful git call, else ``None``."""
        res = self._run(repo, args)
        if res is None or res.returncode != 0:
            return None
        return res.stdout

    # -- facts ------------------------------------------------------------------------------------

    def _idle_enough(self, times: Iterable[datetime | None]) -> bool:
        known = [t for t in times if t is not None]
        return bool(known) and self._now - max(known) > self._idle

    def _prs(self, slug: str | None) -> tuple[list[tuple[str, str]] | None, str | None]:
        if slug is None:
            return None, "origin is not a GitHub remote"
        key = slug.casefold()
        if key not in self._pr_cache:
            left = self._remaining()
            if left < CALL_MIN_S:
                self.budget_exhausted = True
                return None, "no time left for the open PR listing"
            try:
                heads = self._list_prs(slug, min(GH_TIMEOUT_S, left))
            except Exception as exc:  # an injected lister must not sink the run
                heads = None
                err: str | None = f"open PR listing failed: {exc}"
            else:
                err = None if heads is not None else "open PR listing failed or may be truncated"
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
        merges = self._ok(
            facts.path, ["rev-list", "--merges", "-n", "1", f"{facts.main_sha}..{sha}"]
        )
        if merges is None or merges.strip():
            return False  # git cherry cannot see a merge's own edits (gate objection 1)
        out = self._ok(facts.path, ["cherry", facts.main_sha, sha])
        if out is None:
            return False
        return not any(line.startswith("+") for line in out.splitlines())

    def _checked_out(self, repo: Path) -> frozenset[str] | None:
        out = self._ok(repo, ["worktree", "list", "--porcelain"])
        if out is None:
            return None
        prefix = "branch "
        return frozenset(
            line[len(prefix) :].strip() for line in out.splitlines() if line.startswith(prefix)
        )

    def _bundle_heads(self, facts: _CloneFacts, bundle: Path) -> list[str] | None:
        if self._ok(facts.path, ["bundle", "verify", str(bundle)]) is None:
            return None
        out = self._ok(facts.path, ["bundle", "list-heads", str(bundle)])
        if out is None:
            return None
        return [line.split()[0] for line in out.splitlines() if line.strip()]

    def _bundle(self, facts: _CloneFacts, name: str, sha: str) -> tuple[str | None, str]:
        """Write and verify ``state/wip-exports/<clone-id>/<safe-name>-<sha>.bundle``.

        An existing file is reused only when it verifies and lists exactly ``sha``; it is never
        replaced (PR #647 gate objection 3)."""
        stem = f"{safe_name(name)}-{sha}"
        target = self._state / EXPORT_DIR / facts.export_id / f"{stem}.bundle"
        if target.exists():
            if self._bundle_heads(facts, target) == [sha]:
                return str(target), "reused"
            return None, f"existing export {target.name} does not hold exactly {sha}; not replaced"
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return None, f"export dir: {exc}"
        temp_file = target.with_name(f"{stem}.tmp-{os.getpid()}.bundle")
        temp_ref = f"{TEMP_REF_PREFIX}{stem}"
        if self._ok(facts.path, ["update-ref", temp_ref, sha]) is None:
            return None, f"could not create {temp_ref}"
        try:
            args = ["bundle", "create", str(temp_file), temp_ref]
            if facts.main_sha is not None:
                args += ["--not", facts.main_sha]
            if self._ok(facts.path, args) is None:
                return None, "git bundle create failed"
            if self._bundle_heads(facts, temp_file) != [sha]:
                return None, "git bundle verify / list-heads failed"
            try:
                # O_EXCL claims the name, so a file that appeared meanwhile is never replaced.
                os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            except FileExistsError:
                return None, f"export {target.name} appeared meanwhile; not replaced"
            except OSError as exc:
                return None, f"export: {exc}"
            try:
                os.replace(temp_file, target)
            except OSError as exc:
                target.unlink(missing_ok=True)
                return None, f"export move: {exc}"
        finally:
            self._run(facts.path, ["update-ref", "-d", temp_ref])
            with contextlib.suppress(OSError):
                temp_file.unlink(missing_ok=True)
        return str(target), ""

    # -- per clone --------------------------------------------------------------------------------

    def _clone_error(self, project: str, path: Path, reason: str) -> None:
        self._record(
            Decision(
                KIND_CLONE,
                safe_name(path.name),
                str(path),
                project=project,
                action=ACTION_ERROR,
                reason=reason,
            )
        )

    def _clone_facts(self, project: str, path: Path) -> _CloneFacts | None:
        if self._ok(path, ["rev-parse", "--absolute-git-dir"]) is None:
            self._clone_error(project, path, "not a readable git repository")
            return None
        main = self._ok(path, ["rev-parse", "--verify", "-q", f"{MAIN_REF}^{{commit}}"])
        url = self._ok(path, ["remote", "get-url", "origin"])
        parsed = parse_remote_url(url) if url else None
        return _CloneFacts(
            repo=safe_name(path.name),
            project=project,
            path=path,
            export_id=clone_id(project, path),
            main_sha=main.strip() if main else None,
            checked_out=self._checked_out(path),
            slug=f"{parsed[0]}/{parsed[1]}" if parsed else None,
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
        local = self._list_refs(facts, [LOCAL_PREFIX])
        remote = self._list_refs(facts, list(REMOTE_PREFIXES))
        stash = self._list_stash(facts)
        for label, got in (("local wip refs", local), ("remote refs", remote), ("stash", stash)):
            if got is None:
                self._clone_error(project, path, f"could not list {label}; kept (fail closed)")
        if not (local or remote or stash):
            return
        facts.pr_heads, facts.pr_error = self._prs(facts.slug)
        items: list[tuple[str, str, str, str]] = [
            *((KIND_LOCAL, ref, sha, ct) for ref, sha, ct in local or []),
            *((KIND_REMOTE, ref, sha, ct) for ref, sha, ct in remote or []),
        ]
        for pos, (kind, ref, sha, ct) in enumerate(items):
            if self._no_time_for_item():
                left = len(items) - pos + len(stash or [])
                self._not_reached(facts.repo, str(path), left, "refs / stash entries (out of time)")
                return
            d = Decision(kind, facts.repo, ref, sha, facts.project)
            try:
                if kind == KIND_LOCAL:
                    self._local(facts, d, ct)
                else:
                    self._remote(facts, d, ct)
            finally:
                self._record(d)
        if stash:
            self._stashes(facts, stash)

    def _reachable_from_main(self, facts: _CloneFacts, sha: str) -> bool:
        """The tip's exact commits are in origin/main. Then there is nothing to export: a bundle
        that excludes origin/main would be empty, and git refuses to write one."""
        if facts.main_sha is None:
            return False
        res = self._run(facts.path, ["merge-base", "--is-ancestor", sha, facts.main_sha])
        return res is not None and res.returncode == 0

    def _delete_local(self, facts: _CloneFacts, d: Decision) -> None:
        if not self._reachable_from_main(facts, str(d.sha)):
            export, why = self._bundle(facts, d.ref.removeprefix("refs/heads/"), str(d.sha))
            if export is None:
                d.action, d.reason = ACTION_ERROR, f"{why}; kept"
                return
            d.export = export
        now_out = self._checked_out(facts.path)
        if now_out is None or d.ref in now_out:
            d.action = ACTION_ERROR
            d.reason = "checked out (or unreadable) right before delete; kept"
            return
        d.reason = "about to delete"
        if not self._intent(d):
            d.action, d.reason = ACTION_ERROR, "audit row not written; kept"
            return
        if self._ok(facts.path, ["update-ref", "-d", d.ref, str(d.sha)]) is None:
            d.action, d.reason = ACTION_ERROR, "update-ref -d refused (ref moved?); kept"
            return
        d.action, d.reason = ACTION_DELETED, "deleted"

    def _local(self, facts: _CloneFacts, d: Decision, ct: str) -> None:
        sha = str(d.sha)
        name = d.ref.removeprefix("refs/heads/")
        name_thread, stamp = wip_name_facts(name.removeprefix("wip/"))
        d.thread_id = self._thread_for(facts, name, sha) or name_thread
        if facts.checked_out is None:
            d.reason = "checked-out branches unreadable; kept (fail closed)"
            return
        if d.ref in facts.checked_out:
            d.reason = "checked out"
            return
        keep = self._keep_reason(facts, sha)
        if keep is not None:
            d.reason = keep
            return
        if self._criterion_a(facts, sha):
            d.criteria.append("A")
        if self._criterion_b(facts.project, d.thread_id, sha, facts.pr_heads):
            d.criteria.append("B")
        if self._idle_enough([stamp, _from_epoch(ct)]):
            d.criteria.append("C")
        if not d.criteria:
            d.reason = "no criterion holds"
            return
        if self._mode != "on":
            d.action, d.reason = ACTION_WOULD, "shadow"
            return
        self._delete_local(facts, d)

    def _remote(self, facts: _CloneFacts, d: Decision, ct: str) -> None:
        sha = str(d.sha)
        name = d.ref.removeprefix("refs/remotes/origin/")
        if name.startswith("rescue/"):
            thread, stamp = rescue_name_facts(name.removeprefix("rescue/"))
        else:
            thread, stamp = wip_name_facts(name.removeprefix("wip/"))
        d.thread_id = self._thread_for(facts, name, sha) or thread
        keep = self._keep_reason(facts, sha)
        if keep is not None:
            d.reason = keep
            return
        if self._criterion_a(facts, sha):
            d.criteria.append("A")
        if self._criterion_b(facts.project, d.thread_id, sha, facts.pr_heads):
            d.criteria.append("B")
        if self._idle_enough([stamp, _from_epoch(ct)]):
            d.criteria.append("C")
        if not d.criteria:
            d.reason = "no criterion holds"
            return
        d.action, d.reason = ACTION_REMOTE, "origin refs are never deleted (Tier C); report only"

    def _stashes(self, facts: _CloneFacts, entries: list[tuple[int, str, str, str]]) -> None:
        todo: list[tuple[int, str, Decision]] = []
        for pos, (index, sha, ct, message) in enumerate(entries):
            if self._no_time_for_item():
                left = len(entries) - pos + len(todo)
                self._not_reached(facts.repo, str(facts.path), left, "stash entries (out of time)")
                return
            thread = stash_thread(message)
            d = Decision(KIND_STASH, facts.repo, f"stash@{{{index}}}", sha, facts.project, thread)
            keep = self._keep_reason(facts, sha)
            if keep is not None:
                d.reason = keep
            else:
                if self._criterion_b(facts.project, thread, sha, facts.pr_heads):
                    d.criteria.append("B")
                if self._idle_enough([_from_epoch(ct)]):
                    d.criteria.append("C")
                if not d.criteria:
                    d.reason = "no criterion holds"
                elif self._mode != "on":
                    d.action, d.reason = ACTION_WOULD, "shadow"
                else:
                    todo.append((index, sha, d))
                    continue
            self._record(d)
        ordered = sorted(todo, key=lambda t: t[0], reverse=True)
        stopped = False
        for pos, (index, sha, d) in enumerate(ordered):
            if stopped or self._no_time_for_item():
                why = "clone stopped" if stopped else "out of time"
                left = len(ordered) - pos
                self._not_reached(
                    facts.repo, str(facts.path), left, f"stash entries to drop ({why})"
                )
                return
            try:
                if not self._drop_stash(facts, d, index, sha):
                    stopped = True
            finally:
                self._record(d)

    def _drop_stash(self, facts: _CloneFacts, d: Decision, index: int, sha: str) -> bool:
        """Bundle, re-read, drop one entry. ``False`` stops the clone."""
        export, why = self._bundle(facts, "stash", sha)
        if export is None:
            d.action, d.reason = ACTION_ERROR, f"{why}; kept"
            return True
        d.export = export
        current = self._ok(facts.path, ["rev-parse", "-q", "--verify", f"stash@{{{index}}}"])
        if current is None or current.strip() != sha:
            d.action, d.reason = ACTION_ERROR, "stash moved before drop; clone stopped"
            return False
        d.reason = "about to drop"
        if not self._intent(d):
            d.action, d.reason = ACTION_ERROR, "audit row not written; kept"
            return False
        if self._ok(facts.path, ["stash", "drop", "-q", f"stash@{{{index}}}"]) is None:
            d.action, d.reason = ACTION_ERROR, "git stash drop failed; clone stopped"
            return False
        d.action, d.reason = ACTION_DELETED, "dropped"
        return True

    # -- patches ----------------------------------------------------------------------------------

    def _patches(self) -> None:
        by_repo: dict[str, tuple[str, Path] | None] = {}
        for project, path in self._clones.items():
            key = safe_name(path.name)
            # Two clones with one basename cannot say whose patch it is: no project, so no B.
            by_repo[key] = None if key in by_repo else (project, path)
        try:
            patches = sorted(self._state.glob("*-discarded-*.patch"))
        except OSError as exc:
            self._record(
                Decision(KIND_PATCH, "-", str(self._state), action=ACTION_ERROR, reason=f"{exc}")
            )
            return
        for pos, patch in enumerate(patches):
            if self._no_time_for_item():
                left = len(patches) - pos
                self._not_reached("-", str(self._state), left, "patch files (out of time)")
                return
            m = _PATCH_NAME.match(patch.name)
            if m is None:
                continue
            d = Decision(KIND_PATCH, m.group("repo"), str(patch), thread_id=m.group("thread"))
            try:
                self._patch(d, patch, by_repo.get(m.group("repo")), _parse_stamp(m.group("ts")))
            finally:
                self._record(d)

    def _patch(
        self,
        d: Decision,
        patch: Path,
        mapping: tuple[str, Path] | None,
        stamp: datetime | None,
    ) -> None:
        listed = patch.with_name(patch.name[: -len(".patch")] + ".untracked.txt")
        d.project = mapping[0] if mapping else None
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
            return
        if self._criterion_b(d.project, d.thread_id, None, heads):
            d.criteria.append("B")
        if self._idle_enough([stamp, *mtimes]):
            d.criteria.append("C")
        if not d.criteria:
            d.reason = "no criterion holds"
            return
        if self._mode != "on":
            d.action, d.reason = ACTION_WOULD, "shadow"
            return
        d.reason = "about to delete"
        if not self._intent(d):
            d.action, d.reason = ACTION_ERROR, "audit row not written; kept"
            return
        try:
            patch.unlink()
            if listed.exists():
                listed.unlink()
        except OSError as exc:
            d.action, d.reason = ACTION_ERROR, f"delete failed: {exc}"
            return
        d.action, d.reason = ACTION_DELETED, "deleted"

    # -- entry ------------------------------------------------------------------------------------

    def run(self) -> dict[str, Any]:
        if self._mode == "off":
            return self.summary()
        clones = list(self._clones.items())
        for pos, (project, path) in enumerate(clones):
            if self._no_time_for_item():
                self.clones_not_visited = len(clones) - pos
                names = ", ".join(p for p, _ in clones[pos:])
                skipped = self.clones_not_visited
                self._not_reached("-", names, skipped, "clones (out of time)", items=False)
                break
            try:
                self._run_clone(project, path)
            except Exception as exc:  # one clone must never sink the others
                self._clone_error(project, path, f"unexpected: {exc}")
        if self._no_time_for_item():
            self.patches_skipped = True
        else:
            self._patches()
        return self.summary()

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
            "log_errors": self.log_errors,
            "not_reached": self.not_reached,
            "clones_not_visited": self.clones_not_visited,
            "patches_skipped": self.patches_skipped,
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
