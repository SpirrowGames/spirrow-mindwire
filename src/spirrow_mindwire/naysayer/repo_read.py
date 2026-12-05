"""Read-only, sha-pinned repository reader for the naysayer (``repo-read``), PR-1 core.

Thread ``T-naysayer-reads-the-repo-read-only`` (design v1 msg-10566 §1 option A, amended by v2
msg-10569 §1'/§2', v3 msg-10571 §1'', v4 msg-10573, v5 msg-10785; Einstein's go followed v5).

This module is the tool body only: three operations (``read_file`` / ``grep`` / ``list``) over the
git OBJECTS of a fixed commit, and the record of every line range the naysayer was given. How the
operations are exposed to the model (an MCP server, or Lexora translating ``tool_use``) is decided
by S0 and lives elsewhere; nothing here talks to a network or a model.

Contract (each clause pinned by a test in ``tests/test_naysayer_repo_read.py``):

- Only the tree of the commit a source was pinned to is read; there is no checkout and no working
  tree access (``test_reads_objects_not_working_tree``).
- Paths are repository-relative. Absolute paths, ``..`` / ``.`` / empty components, backslashes and
  a leading ``:`` (git pathspec magic) are refused as ``out_of_scope`` before git runs
  (``test_path_validation_refuses``).
- A source may exclude path prefixes (``Engine/Plugins/Marketplace/`` for ``ref:ue``, msg-10571
  §1''); every operation refuses or filters them (``test_excluded_prefix_is_unreadable``).
- A symlink entry returns its target string and is not followed; a submodule entry returns
  ``submodule <path> @ <sha>``; a missing path is ``not_found``
  (``test_symlink_submodule_and_missing``).
- ``grep`` always passes the pattern as the value of ``-e``, so a pattern starting with ``-`` is
  not read as an option (``test_grep_dash_pattern_is_not_an_option``).
- One call returns at most :data:`READ_MAX_LINES` lines / :data:`GREP_MAX_HITS` hits /
  :data:`LIST_MAX_ENTRIES` entries, with a cursor for the rest. This splits one call; it is not a
  cap on the review (msg-10565 premise 3) (``test_paging_cursors``).
- Every line handed back is recorded per ``(source, path)`` in :class:`ReceivedRanges`, the input
  to rule-5 evidence checking (msg-10569 §2' condition iii) (``test_received_ranges_record``).
"""

from __future__ import annotations

import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

READ_MAX_LINES = 400
GREP_MAX_HITS = 200
LIST_MAX_ENTRIES = 1000

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_PAGER": "cat",
    "LC_ALL": "C",
}

ErrorCode = Literal[
    "not_found", "out_of_scope", "not_a_file", "not_text", "unknown_source", "bad_argument"
]

GitRunner = Callable[[Sequence[str]], "subprocess.CompletedProcess[bytes]"]


class RepoReadConfigError(ValueError):
    """A source could not be pinned (bad sha, commit missing from the clone)."""


@dataclass(frozen=True)
class ToolError:
    code: ErrorCode
    message: str

    def to_payload(self) -> dict[str, object]:
        return {"error": self.code, "message": self.message}


@dataclass(frozen=True)
class RepoSource:
    """One readable tree: ``source_id`` (``head`` or ``ref:<name>``) pinned to ``sha``."""

    source_id: str
    git_dir: Path
    sha: str
    excluded_prefixes: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        """The identifier evidence carries, e.g. ``head@<sha>`` / ``ref:ue@<sha>``."""
        return f"{self.source_id}@{self.sha}"


@dataclass
class ReceivedRanges:
    """Line ranges the naysayer actually received, keyed by ``(source_id, path)``.

    Filled from two places: the initial diff hunks (``head`` for the new side, ``base`` for the
    removed side, msg-10569 §2') via :meth:`record`, and every tool reply via :class:`RepoReader`.
    """

    _ranges: dict[tuple[str, str], list[tuple[int, int]]] = field(default_factory=dict)

    def record(self, source_id: str, path: str, start: int, end: int) -> None:
        if start < 1 or end < start:
            return
        self._ranges.setdefault((source_id, path), []).append((start, end))

    def covers(self, source_id: str, path: str, start: int, end: int) -> bool:
        """True when every line in ``start..end`` was received (across any number of replies)."""
        if start < 1 or end < start:
            return False
        spans = sorted(self._ranges.get((source_id, path), []))
        need = start
        for lo, hi in spans:
            if lo > need:
                break
            if hi >= need:
                need = hi + 1
            if need > end:
                return True
        return need > end

    def paths(self) -> list[tuple[str, str]]:
        """Every ``(source_id, path)`` read, in sorted order (rule 14's read list)."""
        return sorted(self._ranges)


def validate_path(path: str, *, allow_empty: bool = False) -> str | None:
    """Return the normalised repo-relative path, or ``None`` when it is out of scope."""
    if path in ("", "."):
        return "" if allow_empty else None
    if "\\" in path or "\x00" in path or path.startswith((":", "/")):
        return None
    if re.match(r"^[A-Za-z]:", path):
        return None
    parts = path.rstrip("/").split("/")
    if any(p in ("", ".", "..") for p in parts):
        return None
    return "/".join(parts)


def _default_runner(git_dir: Path) -> GitRunner:
    import os

    env = {**os.environ, **_GIT_ENV}

    def run(args: Sequence[str]) -> subprocess.CompletedProcess[bytes]:
        return subprocess.run(
            ["git", f"--git-dir={git_dir}", "-c", "core.quotepath=off", *args],
            capture_output=True,
            env=env,
            check=False,
        )

    return run


@dataclass(frozen=True)
class _Entry:
    mode: str
    kind: str
    oid: str
    path: str


class RepoReader:
    """The three ``repo-read`` operations over pinned sources, recording what was returned."""

    def __init__(
        self,
        sources: Sequence[RepoSource],
        *,
        received: ReceivedRanges | None = None,
        runners: Mapping[str, GitRunner] | None = None,
    ) -> None:
        self._sources: dict[str, RepoSource] = {}
        self._runners: dict[str, GitRunner] = {}
        self.received = received if received is not None else ReceivedRanges()
        for src in sources:
            if not _SHA_RE.match(src.sha):
                raise RepoReadConfigError(f"{src.source_id}: sha must be 40 lowercase hex")
            if src.source_id in self._sources:
                raise RepoReadConfigError(f"duplicate source {src.source_id}")
            runner = (runners or {}).get(src.source_id) or _default_runner(src.git_dir)
            probe = runner(["cat-file", "-e", f"{src.sha}^{{commit}}"])
            if probe.returncode != 0:
                raise RepoReadConfigError(f"{src.source_id}: commit {src.sha} not in clone")
            self._sources[src.source_id] = src
            self._runners[src.source_id] = runner

    @property
    def sources(self) -> list[RepoSource]:
        return list(self._sources.values())

    # ── helpers ──────────────────────────────────────────────────────────────────────────────

    def _source(self, source_id: str) -> RepoSource | ToolError:
        src = self._sources.get(source_id)
        if src is None:
            return ToolError("unknown_source", f"no source {source_id!r}")
        return src

    @staticmethod
    def _excluded(src: RepoSource, path: str) -> bool:
        return any(
            path == p.rstrip("/") or path.startswith(p.rstrip("/") + "/")
            for p in src.excluded_prefixes
        )

    def _entry(self, src: RepoSource, path: str) -> _Entry | None:
        out = self._runners[src.source_id](["ls-tree", "-z", src.sha, "--", path])
        if out.returncode != 0:
            return None
        for rec in out.stdout.split(b"\x00"):
            if not rec:
                continue
            meta, _, name = rec.partition(b"\t")
            mode, kind, oid = meta.decode().split(" ")
            if name.decode("utf-8", "surrogateescape") == path:
                return _Entry(mode, kind, oid, path)
        return None

    def _blob(self, src: RepoSource, oid: str) -> bytes | None:
        out = self._runners[src.source_id](["cat-file", "blob", oid])
        return out.stdout if out.returncode == 0 else None

    def _checked(self, source_id: str, path: str) -> tuple[RepoSource, str] | ToolError:
        src = self._source(source_id)
        if isinstance(src, ToolError):
            return src
        norm = validate_path(path)
        if norm is None or self._excluded(src, norm):
            return ToolError("out_of_scope", f"path {path!r} is outside the readable tree")
        return src, norm

    # ── operations ───────────────────────────────────────────────────────────────────────────

    def read_file(
        self, source_id: str, path: str, start: int = 1, end: int | None = None
    ) -> dict[str, object] | ToolError:
        """Return lines ``start..end`` (1-based, inclusive), at most :data:`READ_MAX_LINES`."""
        checked = self._checked(source_id, path)
        if isinstance(checked, ToolError):
            return checked
        src, norm = checked
        if start < 1 or (end is not None and end < start):
            return ToolError("bad_argument", "start must be >= 1 and end >= start")
        entry = self._entry(src, norm)
        if entry is None:
            return ToolError("not_found", f"{norm} not in {src.label}")
        if entry.kind == "commit":
            return {
                "source": src.label,
                "path": norm,
                "submodule": f"submodule {norm} @ {entry.oid}",
            }
        if entry.kind == "tree":
            return ToolError("not_a_file", f"{norm} is a directory; use list")
        data = self._blob(src, entry.oid)
        if data is None:
            return ToolError("not_found", f"{norm} blob unreadable in {src.label}")
        if entry.mode == "120000":
            return {
                "source": src.label,
                "path": norm,
                "symlink_target": data.decode("utf-8", "replace"),
            }
        if b"\x00" in data:
            return ToolError("not_text", f"{norm} is binary")
        lines = data.decode("utf-8", "replace").splitlines()
        total = len(lines)
        last = min(end if end is not None else total, total, start + READ_MAX_LINES - 1)
        chunk = lines[start - 1 : last] if start <= total else []
        if chunk:
            self.received.record(src.source_id, norm, start, last)
        payload: dict[str, object] = {
            "source": src.label,
            "path": norm,
            "total_lines": total,
            "lines": [{"n": start + i, "text": t} for i, t in enumerate(chunk)],
        }
        wanted_end = end if end is not None else total
        if chunk and last < min(wanted_end, total):
            payload["next_start"] = last + 1
        return payload

    def grep(
        self, source_id: str, pattern: str, path_glob: str = "", cursor: int = 0
    ) -> dict[str, object] | ToolError:
        """Search the pinned tree (extended regex); at most :data:`GREP_MAX_HITS` hits per call."""
        src = self._source(source_id)
        if isinstance(src, ToolError):
            return src
        if not pattern:
            return ToolError("bad_argument", "pattern must not be empty")
        if cursor < 0:
            return ToolError("bad_argument", "cursor must be >= 0")
        args = ["grep", "-n", "-z", "-I", "-E", "-e", pattern, src.sha, "--"]
        if path_glob:
            if validate_path(
                path_glob.replace("*", "x").replace("?", "x")
            ) is None or path_glob.startswith(":"):
                return ToolError("out_of_scope", f"pathspec {path_glob!r} is outside the tree")
            args.append(path_glob)
        out = self._runners[src.source_id](args)
        if out.returncode not in (0, 1):
            return ToolError("bad_argument", out.stderr.decode("utf-8", "replace").strip()[:300])
        prefix = f"{src.sha}:"
        hits: list[tuple[str, int, str]] = []
        for raw in out.stdout.decode("utf-8", "replace").splitlines():
            parts = raw.split("\x00", 2)
            if len(parts) != 3 or not parts[0].startswith(prefix):
                continue
            path = parts[0][len(prefix) :]
            if self._excluded(src, path):
                continue
            hits.append((path, int(parts[1]), parts[2]))
        page = hits[cursor : cursor + GREP_MAX_HITS]
        for path, line, _ in page:
            self.received.record(src.source_id, path, line, line)
        payload: dict[str, object] = {
            "source": src.label,
            "total_hits": len(hits),
            "hits": [{"path": p, "n": n, "text": t} for p, n, t in page],
        }
        if cursor + GREP_MAX_HITS < len(hits):
            payload["next_cursor"] = cursor + GREP_MAX_HITS
        return payload

    def list(
        self, source_id: str, path: str = "", cursor: int = 0
    ) -> dict[str, object] | ToolError:
        """List one directory of the pinned tree; at most :data:`LIST_MAX_ENTRIES` per call."""
        src = self._source(source_id)
        if isinstance(src, ToolError):
            return src
        norm = validate_path(path, allow_empty=True)
        if norm is None or (norm and self._excluded(src, norm)):
            return ToolError("out_of_scope", f"path {path!r} is outside the readable tree")
        if cursor < 0:
            return ToolError("bad_argument", "cursor must be >= 0")
        if norm:
            entry = self._entry(src, norm)
            if entry is None:
                return ToolError("not_found", f"{norm} not in {src.label}")
            if entry.kind != "tree":
                return ToolError("not_a_file", f"{norm} is not a directory; use read_file")
        treeish = f"{src.sha}:{norm}" if norm else src.sha
        out = self._runners[src.source_id](["ls-tree", "-z", treeish])
        if out.returncode != 0:
            return ToolError("not_found", f"{norm} not in {src.label}")
        entries: list[dict[str, str]] = []
        for rec in out.stdout.split(b"\x00"):
            if not rec:
                continue
            meta, _, name_b = rec.partition(b"\t")
            mode, kind, _oid = meta.decode().split(" ")
            name = name_b.decode("utf-8", "replace")
            full = f"{norm}/{name}" if norm else name
            if self._excluded(src, full):
                continue
            label = {"tree": "dir", "commit": "submodule"}.get(kind, "file")
            if mode == "120000":
                label = "symlink"
            entries.append({"name": name, "type": label})
        page = entries[cursor : cursor + LIST_MAX_ENTRIES]
        payload: dict[str, object] = {
            "source": src.label,
            "path": norm,
            "entries": page,
        }
        if cursor + LIST_MAX_ENTRIES < len(entries):
            payload["next_cursor"] = cursor + LIST_MAX_ENTRIES
        return payload
