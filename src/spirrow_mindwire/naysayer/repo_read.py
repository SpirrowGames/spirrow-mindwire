"""Read-only, sha-pinned repository reader for the naysayer (``repo-read``), PR-1 core.

Thread ``T-naysayer-reads-the-repo-read-only`` (design v1 msg-10566 §1 option A, amended by v2
msg-10569 §1'/§2', v3 msg-10571 §1'', v4 msg-10573, v5 msg-10785; Einstein's go followed v5).

This module is the tool body only: three operations (``read_file`` / ``grep`` / ``list``) over the
git OBJECTS of a fixed commit, and the record of every line range the naysayer was given. How the
operations are exposed to the model (an MCP server, or Lexora translating ``tool_use``) is decided
by S0 and lives elsewhere; nothing here talks to a network or a model.

Contract (each clause pinned by a test in ``tests/test_naysayer_repo_read.py``):

- Only the tree of the commit a source was pinned to is read; there is no checkout and no working
  tree access (``test_reads_objects_not_working_tree``). Every git call runs with
  ``--no-replace-objects``, so a ``refs/replace`` entry cannot substitute another object for the
  pinned one (``test_replace_refs_are_ignored``).
- Lines are numbered by LF only, the way ``git grep`` numbers them, so ``read_file`` and ``grep``
  agree on coordinates even when a line holds ``\\v`` / ``\\f`` / U+2028; grep records are parsed
  by their NUL-delimited name and line number, so a filename containing LF is returned intact
  (``test_lf_line_numbering_matches_grep``).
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

import contextlib
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol

READ_MAX_LINES = 400
GREP_MAX_HITS = 200
LIST_MAX_ENTRIES = 1000

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_GIT_ENV = {
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_CONFIG_GLOBAL": "",
    "GIT_TERMINAL_PROMPT": "0",
    "GIT_PAGER": "cat",
    "GIT_NO_REPLACE_OBJECTS": "1",
    "LC_ALL": "C",
}

ErrorCode = Literal[
    "not_found", "out_of_scope", "not_a_file", "not_text", "unknown_source", "bad_argument"
]

GitRunner = Callable[[Sequence[str]], "subprocess.CompletedProcess[bytes]"]


class RepoReadConfigError(ValueError):
    """A source could not be pinned (bad sha, commit missing from the clone)."""


class RepoReadGitError(RuntimeError):
    """A git call failed while the driver was checking a citation."""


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


def _line_text(raw: bytes) -> str:
    if raw.endswith(b"\r"):
        raw = raw[:-1]
    return raw.decode("utf-8", "replace")


def _split_lf(data: bytes) -> list[str]:
    """Split on LF only, as git numbers lines; a final LF does not open an extra line."""
    if not data:
        return []
    parts = data.split(b"\n")
    if parts[-1] == b"":
        parts.pop()
    return [_line_text(p) for p in parts]


def _parse_grep_z(out: bytes) -> list[tuple[str, int, str]]:
    """Parse ``git grep -n -z`` records: ``<name>NUL<line>NUL<text>LF``.

    The name is NUL-terminated and may itself contain LF; the text cannot contain LF (git
    splits on it) but may hold any other separator. A record that does not parse is dropped.
    """
    hits: list[tuple[str, int, str]] = []
    pos = 0
    while pos < len(out):
        n1 = out.find(b"\x00", pos)
        n2 = out.find(b"\x00", n1 + 1) if n1 >= 0 else -1
        if n2 < 0:
            break
        eol = out.find(b"\n", n2 + 1)
        if eol < 0:
            eol = len(out)
        name = out[pos:n1].decode("utf-8", "replace")
        num = out[n1 + 1 : n2]
        text = out[n2 + 1 : eol]
        pos = eol + 1
        if num.isdigit():
            hits.append((name, int(num), _line_text(text)))
    return hits


#: Deadline for one git process. A stalled process (transport, credential helper) is killed
#: together with its process group and reported as exit :data:`GIT_TIMEOUT_EXIT`
#: (tests/test_naysayer_gather_pr.py::test_stalled_git_is_killed_and_reported).
GIT_TIMEOUT_S = 600.0
GIT_TIMEOUT_EXIT = 124
#: Exit reported when stdout passed ``max_output``; the process is killed as on timeout
#: (tests/test_naysayer_gather_pr.py::test_output_over_the_cap_is_cut_while_reading).
GIT_OUTPUT_LIMIT_EXIT = 125
#: Exit reported when reading the child's output failed: a partial capture is never returned
#: as a result, whatever the child's own exit status
#: (tests/test_naysayer_gather_pr.py::test_read_failure_after_partial_output_is_not_success).
GIT_CAPTURE_FAILED_EXIT = 126
#: One shared allowance for everything after a kill: reaping the child and stopping the
#: reader threads together. The readers never block on the pipe (they poll it), so each stops
#: within one poll interval of being cancelled and closes its own pipe end, even while a
#: descendant still holds or writes to the other end
#: (tests/test_naysayer_gather_pr.py::test_descendant_holding_the_pipe_does_not_hang_cleanup,
#: tests/test_naysayer_gather_pr.py::test_surviving_writer_is_not_captured_after_return).
CLEANUP_S = 5.0
#: Name of :func:`run_bounded`'s reader threads, so a caller can find them.
READER_THREAD_NAME = "run_bounded-reader"
_POLL_S = 0.02
_CHUNK = 65536
_STDERR_KEEP = 64 * 1024


def _pipe_poller(f: Any) -> Callable[[], bytes | None]:
    """A non-blocking read of pipe ``f``: bytes, ``b""`` at EOF, ``None`` when nothing waits.

    Raises ``OSError`` on a read failure (distinct from EOF).
    """
    fd = f.fileno()
    if sys.platform == "win32":
        import _winapi
        import msvcrt

        handle = msvcrt.get_osfhandle(fd)

        def poll_win() -> bytes | None:
            try:
                avail = _winapi.PeekNamedPipe(handle, 0)[0]  # size 0: (avail, left)
            except BrokenPipeError:
                return b""  # the write end is closed and the pipe is drained: EOF
            if not avail:
                return None
            return os.read(fd, min(int(avail), _CHUNK))

        return poll_win
    import select

    # poll(), not select(): select() refuses a descriptor at or above FD_SETSIZE (1024),
    # which a busy host legitimately hands out
    # (tests/test_naysayer_gather_pr.py::test_posix_poller_reads_a_descriptor_above_fd_setsize).
    poller = select.poll()
    poller.register(fd, select.POLLIN | select.POLLPRI)

    def poll_posix() -> bytes | None:
        if not poller.poll(0):
            return None
        return os.read(fd, _CHUNK)  # b"" at EOF (POLLHUP with nothing left)

    return poll_posix


def run_bounded(
    argv: Sequence[str],
    env: Mapping[str, str],
    timeout: float = GIT_TIMEOUT_S,
    *,
    max_output: int | None = None,
) -> subprocess.CompletedProcess[bytes]:
    """Run ``argv`` capturing output, bounded in time and (optionally) in stdout bytes.

    Output is polled in chunks by reader threads, so stdout past ``max_output`` is never held:
    the process is killed and exit :data:`GIT_OUTPUT_LIMIT_EXIT` returned. On expiry the
    process group is killed and exit :data:`GIT_TIMEOUT_EXIT` returned. A failed read returns
    exit :data:`GIT_CAPTURE_FAILED_EXIT` with no output. On every failure path the readers
    are cancelled (they stop capturing at once) and the call waits at most :data:`CLEANUP_S`
    in total for the child and the readers; each reader closes its own pipe end when it stops.
    """
    import threading

    posix = sys.platform != "win32"
    proc = subprocess.Popen(
        list(argv),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=dict(env),
        start_new_session=posix,
    )
    assert proc.stdout is not None and proc.stderr is not None
    out = bytearray()
    err = bytearray()
    over = threading.Event()
    failed = threading.Event()
    cancel = threading.Event()
    done_out = threading.Event()
    done_err = threading.Event()

    eof_out = threading.Event()
    eof_err = threading.Event()

    def pump(
        f: Any, done: threading.Event, eof: threading.Event, sink: Callable[[bytes], bool]
    ) -> None:
        # Success is explicit: only a clean EOF sets ``eof``. Any exception at all (not just
        # OSError: a MemoryError growing the buffer, a bug) is a capture failure
        # (tests/test_naysayer_gather_pr.py::test_unexpected_reader_exception_is_not_success).
        try:
            poll = _pipe_poller(f)
            while not cancel.is_set():
                chunk = poll()
                if chunk is None:
                    cancel.wait(_POLL_S)
                    continue
                if not chunk:
                    eof.set()
                    return
                if not sink(chunk):
                    return
        except Exception:
            failed.set()
        finally:
            with contextlib.suppress(OSError, ValueError):
                f.close()
            done.set()

    def sink_out(chunk: bytes) -> bool:
        if cancel.is_set():
            return False
        if max_output is not None and len(out) + len(chunk) > max_output:
            over.set()
            return False
        out.extend(chunk)
        return True

    def sink_err(chunk: bytes) -> bool:
        if cancel.is_set():
            return False
        err.extend(chunk)
        del err[:-_STDERR_KEEP]
        return True

    for f, done, eof, sink in (
        (proc.stdout, done_out, eof_out, sink_out),
        (proc.stderr, done_err, eof_err, sink_err),
    ):
        threading.Thread(
            target=pump, args=(f, done, eof, sink), name=READER_THREAD_NAME, daemon=True
        ).start()
    deadline = time.monotonic() + max(0.0, timeout)
    while not (over.is_set() or failed.is_set()):
        left = deadline - time.monotonic()
        if left <= 0:
            break
        if done_out.wait(min(left, 0.05)) and done_err.wait(max(0.0, min(left, CLEANUP_S))):
            if over.is_set() or failed.is_set():
                break
            if not (eof_out.is_set() and eof_err.is_set()):
                failed.set()  # a reader ended without a clean EOF: never a success
                break
            try:
                rc = proc.wait(max(0.0, deadline - time.monotonic()))
            except subprocess.TimeoutExpired:
                break
            return subprocess.CompletedProcess(list(argv), rc, bytes(out), bytes(err))
    cancel.set()
    out.clear()
    _kill_bounded(proc, posix, (done_out, done_err))
    if over.is_set():
        code, why = GIT_OUTPUT_LIMIT_EXIT, b"output limit"
    elif failed.is_set():
        code, why = GIT_CAPTURE_FAILED_EXIT, b"capture failed"
    else:
        code, why = GIT_TIMEOUT_EXIT, b"timeout"
    return subprocess.CompletedProcess(list(argv), code, b"", why)


def _kill_bounded(proc: subprocess.Popen[bytes], posix: bool, readers: Sequence[Any]) -> None:
    end = time.monotonic() + CLEANUP_S
    if posix and sys.platform != "win32":
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()
    with contextlib.suppress(subprocess.TimeoutExpired):
        proc.wait(max(0.0, end - time.monotonic()))
    for ev in readers:
        ev.wait(max(0.0, end - time.monotonic()))


class BoundedGitRunner(Protocol):
    """A :data:`GitRunner` that also takes a per-call deadline and stdout cap."""

    def __call__(
        self,
        args: Sequence[str],
        *,
        timeout: float = GIT_TIMEOUT_S,
        max_output: int | None = None,
    ) -> subprocess.CompletedProcess[bytes]: ...


def git_runner(git_dir: Path) -> BoundedGitRunner:
    import os

    env = {**os.environ, **_GIT_ENV}

    def run(
        args: Sequence[str],
        *,
        timeout: float = GIT_TIMEOUT_S,
        max_output: int | None = None,
    ) -> subprocess.CompletedProcess[bytes]:
        return run_bounded(
            [
                "git",
                "--no-replace-objects",
                f"--git-dir={git_dir}",
                "-c",
                "core.quotepath=off",
                *args,
            ],
            env,
            timeout,
            max_output=max_output,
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
            runner = (runners or {}).get(src.source_id) or git_runner(src.git_dir)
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

    def pinned_lines(self, source_id: str, path: str) -> list[str] | None:
        """The LF-split lines of a text blob at the pinned commit, for the driver's own checks.

        Unlike :meth:`read_file` this records nothing in :attr:`received`: the driver reading a
        file to verify a citation is not the naysayer receiving it (pinned by
        ``tests/test_naysayer_repo_read_verify.py::test_driver_reads_are_not_received``).
        ``None`` for anything ``read_file`` would refuse or that is not a regular text file.
        A git failure raises :class:`RepoReadGitError` instead of reading as "not there", so
        the driver can tell a broken check from a wrong citation (msg-10571 §2''; pinned by
        ``tests/test_naysayer_repo_read_verify.py::test_check_exception_is_review_failed``).
        """
        checked = self._checked(source_id, path)
        if isinstance(checked, ToolError):
            return None
        src, norm = checked
        run = self._runners[src.source_id]
        if run(["ls-tree", "-z", src.sha, "--", norm]).returncode != 0:
            raise RepoReadGitError(f"ls-tree failed for {src.label}:{norm}")
        entry = self._entry(src, norm)
        if entry is None or entry.kind != "blob" or entry.mode == "120000":
            return None
        blob = run(["cat-file", "blob", entry.oid])
        if blob.returncode != 0:
            raise RepoReadGitError(f"cat-file failed for {src.label}:{norm}")
        if b"\x00" in blob.stdout:
            return None
        return _split_lf(blob.stdout)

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
        lines = _split_lf(data)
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
        for path, line, text in _parse_grep_z(out.stdout):
            if not path.startswith(prefix):
                continue
            path = path[len(prefix) :]
            if self._excluded(src, path):
                continue
            hits.append((path, line, text))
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
