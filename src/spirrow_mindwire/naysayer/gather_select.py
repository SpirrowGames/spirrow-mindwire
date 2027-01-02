"""Which code the PR gate attaches for a PR head (msg-13974 §A, selection per msg-15918/15919).

T-naysayer-reads-the-repo-read-only, PR 1b. Input: the full PR diff (``.naysayer-ignore``
already applied by the caller, before any shortening) and the verified head commit in the
gate's bare repository. Everything is read from that commit's objects, never a working tree.

- Changed lines come from walking each hunk with old/new counters: ``+`` rows are changed head
  lines, context rows never are, and a run of ``-`` rows not followed by ``+`` rows is a
  *boundary* between two surviving head lines (a ``-`` run followed by ``+`` rows is a
  modification, located by its ``+`` rows). Tests are in ``tests/test_naysayer_gather_select.py``
  (``test_adjacent_unedited_function_not_selected``,
  ``test_interior_deletion_selects_surviving_function``).
- Python: every ``def`` / ``async def`` / ``class`` containing a changed line, decorators
  included, is a containing definition; the outermost is attached whole and every containing
  name is searched. A deletion boundary belongs to a definition only when the surviving lines
  on both sides are inside it, so deleting a whole function next to an unchanged one selects
  neither neighbour (``test_whole_definition_deleted_next_to_unchanged_one``). Changed lines no
  definition contains, an unowned boundary, a file that does not parse, and every non-Python
  file get the changed range with :data:`CONTEXT_LINES` lines either side.
- Names on removed ``def`` / ``class`` lines are searched too. Search is
  ``git grep -n -w -F`` at the head; exit 1 is "no matches", any other non-zero exit raises
  :class:`GatherError` (``test_unreferenced_deleted_function_is_not_a_failure``). A hit whose
  path is not eligible (ignore rules) is dropped before anything is read
  (``test_ignored_caller_is_not_attached``).
- Ranges are merged per file, and during selection each blob is read once per path (the
  later ``gather_spans`` materialisation reads through its own reader). There is no cap on the
  number of names or hits; the search stage is bounded only by :data:`MAX_SEARCH_SECONDS` and
  :data:`MAX_SEARCH_OUTPUT_BYTES`, whose exhaustion is ``gather_failed``, never a cut review.
  Both are enforced inside each grep: it gets the remaining time as its deadline and the
  remaining bytes as a stdout cap read in chunks
  (tests/test_naysayer_gather_pr.py::test_output_over_the_cap_is_cut_while_reading), and the
  clock is checked again while hits are processed and before returning
  (tests/test_naysayer_gather_select.py::
  test_final_search_crossing_the_deadline_is_a_gather_error).
- A deleted file (``+++ /dev/null``) keeps its old path for eligibility and contributes its
  removed names only (``test_deleted_file_callers_are_searched``).
"""

from __future__ import annotations

import ast
import re
import subprocess
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer.config_keys import config_format, file_keys
from spirrow_mindwire.naysayer.repo_read import (
    GIT_OUTPUT_LIMIT_EXIT,
    GIT_TIMEOUT_EXIT,
    GIT_TIMEOUT_S,
    BoundedGitRunner,
    GitRunner,
)

CONTEXT_LINES = 20
#: Resource guards on the search stage (PR author controls the names). Exhausting either is a
#: :class:`GatherError`, i.e. ``gather_failed``: the review goes on with today's prompt, so this
#: bounds host work, not the review (tests/test_naysayer_gather_select.py::
#: test_search_budget_exhaustion_is_a_gather_error).
MAX_SEARCH_OUTPUT_BYTES = 64 * 1024 * 1024
MAX_SEARCH_SECONDS = 1200.0
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_REMOVED_DEF_RE = re.compile(r"^\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")


class GatherError(Exception):
    """A real git failure while selecting; the caller falls back to ``gather_failed``."""


class _BudgetError(GatherError):
    """The search time or output budget ran out (a :class:`GatherError` for the symbol stage)."""


@dataclass
class FileChange:
    path: str
    added: set[int] = field(default_factory=set)
    #: ``b`` means "between head lines b and b+1" (0 = before line 1).
    boundaries: set[int] = field(default_factory=set)
    removed_names: set[str] = field(default_factory=set)
    #: The file is gone at the head: only its removed names are used, no head spans.
    deleted: bool = False
    #: Texts of the ``+`` / ``-`` rows, kept for settings files only (PR 1b-2, #808 advisory 6;
    #: tests/test_naysayer_config_keys.py::test_changed_text_is_kept_for_settings_files_only).
    added_text: list[str] = field(default_factory=list)
    removed_text: list[str] = field(default_factory=list)

    @property
    def is_config(self) -> bool:
        return config_format(self.path) is not None


_C_ESCAPES = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}


def _unquote(body: str) -> str:
    """Decode git's C-style quoted path body (octal bytes as UTF-8); raise on a bad escape."""
    out = bytearray()
    i = 0
    while i < len(body):
        ch = body[i]
        if ch != "\\":
            out += ch.encode("utf-8")
            i += 1
            continue
        nxt = body[i + 1 : i + 2]
        if nxt in _C_ESCAPES:
            out.append(_C_ESCAPES[nxt])
            i += 2
        elif len(body) >= i + 4 and all(c in "01234567" for c in body[i + 1 : i + 4]):
            out.append(int(body[i + 1 : i + 4], 8))
            i += 4
        else:
            raise GatherError("bad quoted path in diff header")
    return out.decode("utf-8", "surrogateescape")


def _header_path(line: str, prefix: str) -> str | None:
    """The repository path on a ``--- `` / ``+++ `` header, or ``None`` for ``/dev/null``.

    Handles git's C-quoted form (non-ASCII, under ``core.quotePath``) and the tab git appends
    after an unquoted name containing a space
    (tests/test_naysayer_gather_select.py::test_quoted_and_spaced_paths_are_decoded).
    """
    rest = line[4:].rstrip("\n")
    if rest.startswith('"'):
        end = rest.rfind('"')
        if end <= 0:
            raise GatherError("bad quoted path in diff header")
        rest = _unquote(rest[1:end])
    else:
        rest = rest.split("\t", 1)[0]
        if rest == "/dev/null":
            return None
    return rest[len(prefix) :] if rest.startswith(prefix) else rest


def parse_changes(diff_text: str) -> list[FileChange]:
    """Changed head lines, deletion boundaries and removed definition names, per head path."""
    files: list[FileChange] = []
    cur: FileChange | None = None
    removed_names: set[str] = set()
    old_path: str | None = None
    old_left = new_left = 0
    new_no = 0
    pending: int | None = None  # boundary of the current ``-`` run, kept unless ``+`` follows

    def settle(replaced: bool) -> None:
        nonlocal pending
        if pending is not None and cur is not None and not replaced:
            cur.boundaries.add(pending)
        pending = None

    for line in diff_text.splitlines():
        if line.startswith("diff --git "):
            settle(False)
            cur = None
            removed_names = set()
            old_path = None
            old_left = new_left = 0
            continue
        if old_left == 0 and new_left == 0:
            if line.startswith("--- "):
                old_path = _header_path(line, "a/")
                continue
            if line.startswith("+++ "):
                path = _header_path(line, "b/")
                if path is not None:
                    cur = FileChange(path)
                elif old_path is not None:
                    # A deleted file: keep its old path (for eligibility) and removed names.
                    cur = FileChange(old_path, deleted=True)
                else:
                    cur = None
                if cur is not None:
                    cur.removed_names = removed_names
                    files.append(cur)
                continue
            m = _HUNK_RE.match(line)
            if m:
                old_left = int(m.group(2) or "1")
                new_left = int(m.group(4) or "1")
                new_no = int(m.group(3))
                # A zero-length new side names the line *before* the gap.
                if new_left == 0:
                    new_no += 1
            continue
        if line.startswith("\\"):
            continue
        tag, text = line[:1], line[1:]
        if tag == "-":
            old_left -= 1
            if cur is not None and cur.is_config:
                cur.removed_text.append(text)
            m2 = _REMOVED_DEF_RE.match(text)
            if m2:
                removed_names.add(m2.group(1))
            if pending is None:
                pending = new_no - 1
            if old_left == 0 and new_left == 0:
                settle(False)  # the hunk ends on a deletion: never carried into the next hunk
            continue
        settle(tag == "+")
        if tag == "+":
            new_left -= 1
            if cur is not None:
                cur.added.add(new_no)
                if cur.is_config:
                    cur.added_text.append(text)
            new_no += 1
        else:
            old_left -= 1
            new_left -= 1
            new_no += 1
        if old_left == 0 and new_left == 0:
            settle(False)
    settle(False)  # EOF
    return files


@dataclass(frozen=True)
class _Def:
    start: int
    end: int
    name: str


def _definitions(source: str) -> list[_Def] | None:
    try:
        tree = ast.parse(source)
    except (SyntaxError, ValueError):
        return None
    out: list[_Def] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            start = min([node.lineno, *(d.lineno for d in node.decorator_list)])
            out.append(_Def(start, node.end_lineno or node.lineno, node.name))
    return out


def _merge(ranges: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    merged: list[tuple[int, int]] = []
    for s, e in sorted(ranges):
        if merged and s <= merged[-1][1] + 1:
            merged[-1] = (merged[-1][0], max(merged[-1][1], e))
        else:
            merged.append((s, e))
    return merged


def _window(line: int) -> tuple[int, int]:
    return max(1, line - CONTEXT_LINES), line + CONTEXT_LINES


def _select_file(fc: FileChange, lines: list[str] | None, names: set[str]) -> list[tuple[int, int]]:
    ranges: list[tuple[int, int]] = []
    defs = _definitions("\n".join(lines) + "\n") if lines and fc.path.endswith(".py") else None
    for ln in sorted(fc.added):
        owners = [d for d in defs or () if d.start <= ln <= d.end]
        if owners:
            names.update(d.name for d in owners)
            outer = min(owners, key=lambda d: (d.start, -d.end))
            ranges.append((outer.start, outer.end))
        else:
            ranges.append(_window(ln))
    for b in sorted(fc.boundaries):
        owners = [d for d in defs or () if d.start <= b and b + 1 <= d.end]
        if owners:
            names.update(d.name for d in owners)
            outer = min(owners, key=lambda d: (d.start, -d.end))
            ranges.append((outer.start, outer.end))
        else:
            ranges.append(_window(max(1, b)))
    return ranges


def grep_name(run: GitRunner, sha: str, name: str) -> list[tuple[str, int]]:
    """``(path, line)`` hits for ``name`` at ``sha``; exit 1 is no hits, other failures raise."""
    return _parse_grep(run(_grep_args(sha, name)), sha)


def _grep_args(sha: str, name: str) -> list[str]:
    return ["grep", "-n", "-z", "-w", "-F", "-e", name, sha]


def _parse_grep(
    out: subprocess.CompletedProcess[bytes],
    sha: str,
    still_in_time: Callable[[], None] = lambda: None,
) -> list[tuple[str, int]]:
    if out.returncode == 1:
        return []
    if out.returncode == GIT_OUTPUT_LIMIT_EXIT:
        raise _BudgetError("search output budget exhausted")
    if out.returncode == GIT_TIMEOUT_EXIT:
        raise _BudgetError("search time budget exhausted")
    if out.returncode != 0:
        raise GatherError(f"git grep exit={out.returncode}")
    hits: list[tuple[str, int]] = []
    prefix = f"{sha}:".encode()
    for i, rec in enumerate(out.stdout.split(b"\n")):
        if i % 4096 == 0:
            still_in_time()
        parts = rec.split(b"\x00")
        if len(parts) < 3 or not parts[0].startswith(prefix) or not parts[1].isdigit():
            continue
        hits.append((parts[0][len(prefix) :].decode("utf-8", "surrogateescape"), int(parts[1])))
    return hits


def select_spans(
    diff_text: str,
    *,
    sha: str,
    read_lines: Callable[[str], list[str] | None],
    run: BoundedGitRunner,
    eligible: Callable[[str], bool],
    source_id: str = "head",
    max_output_bytes: int = MAX_SEARCH_OUTPUT_BYTES,
    max_seconds: float = MAX_SEARCH_SECONDS,
    clock: Callable[[], float] = time.monotonic,
    not_attached: list[at.NotAttached] | None = None,
) -> list[at.SpanRequest]:
    """The span requests for the PR, changed units first, then symbol hits, then config hits.

    Settings-key readers (PR 1b-2) are searched only after every symbol search has finished,
    and their requests come after the symbol callers at the same priority, so the prompt fit
    (which drops the last-added first within a priority) drops them before any symbol caller
    (tests/test_naysayer_config_keys.py::test_config_search_leaves_symbol_attachments_unchanged).
    A budget that runs out during the config stage keeps the symbol results and lists
    ``config_search_budget`` in ``not_attached``
    (tests/test_naysayer_config_keys.py::test_config_budget_exhaustion_keeps_symbol_spans).
    """
    notes = not_attached if not_attached is not None else []
    cache: dict[str, list[str] | None] = {}

    def lines_of(path: str) -> list[str] | None:
        if path not in cache:
            cache[path] = read_lines(path)
        return cache[path]

    names: set[str] = set()
    config_keys: set[str] = set()
    per_file: dict[str, list[tuple[int, int]]] = {}
    for fc in parse_changes(diff_text):
        if not eligible(fc.path):
            continue
        names |= fc.removed_names
        fmt = config_format(fc.path)
        if fmt is not None and (fc.added_text or fc.removed_text):
            head = [] if fc.deleted else (lines_of(fc.path) or [])
            keys, found_any = file_keys(
                fmt, [*fc.added_text, *fc.removed_text], [*head, *fc.removed_text]
            )
            if found_any:
                config_keys |= keys
            else:
                notes.append(at.NotAttached(f"{source_id}:{fc.path}", "config_key_unresolved"))
        if fc.deleted:
            continue
        per_file.setdefault(fc.path, []).extend(_select_file(fc, lines_of(fc.path), names))
    changed = {p: _merge(r) for p, r in per_file.items()}
    hits: dict[str, list[tuple[int, int]]] = {}
    started = clock()
    spent = 0

    def left() -> float:
        rest = max_seconds - (clock() - started)
        if rest <= 0:
            raise _BudgetError("search time budget exhausted")
        return rest

    def still_in_time() -> None:
        left()

    for name in sorted(names):
        # Each grep gets the remaining time and the remaining byte allowance, enforced while
        # its output is read (run_bounded), so neither budget is checked only after the fact.
        out = run(
            _grep_args(sha, name),
            timeout=min(GIT_TIMEOUT_S, left()),
            max_output=max_output_bytes - spent,
        )
        found = _parse_grep(out, sha, still_in_time)
        spent += len(out.stdout)
        for i, (path, ln) in enumerate(found):
            if i % 4096 == 0:
                still_in_time()
            if not eligible(path):
                continue
            if any(s <= ln <= e for s, e in changed.get(path, ())):
                continue
            hits.setdefault(path, []).append(_window(ln))
    reqs = [
        at.SpanRequest(source_id, p, s, e, at.Priority.CHANGED_UNIT)
        for p, rs in changed.items()
        for s, e in rs
    ]
    reqs += [
        at.SpanRequest(source_id, p, s, e, at.Priority.CALLER)
        for p, rs in hits.items()
        for s, e in _merge(rs)
    ]
    # Last reading of the clock for the symbol stage, after the caller ranges are merged:
    # nothing of that stage can cross the budget unseen (tests/test_naysayer_gather_select.py::
    # test_deadline_crossed_while_merging_caller_ranges_is_a_gather_error).
    still_in_time()
    reqs += _config_requests(
        config_keys,
        sha,
        run,
        eligible,
        source_id,
        changed,
        hits,
        left,
        still_in_time,
        max_output_bytes - spent,
        notes,
    )
    return reqs


def _config_requests(
    config_keys: set[str],
    sha: str,
    run: BoundedGitRunner,
    eligible: Callable[[str], bool],
    source_id: str,
    changed: dict[str, list[tuple[int, int]]],
    hits: dict[str, list[tuple[int, int]]],
    left: Callable[[], float],
    still_in_time: Callable[[], None],
    allowance: int,
    notes: list[at.NotAttached],
) -> list[at.SpanRequest]:
    """Readers of changed settings keys, searched with what is left of the shared budget.

    A budget that runs out here (during a grep, while reading hits, or at the final clock
    reading) drops only these requests and records ``config_search_budget``
    (tests/test_naysayer_config_keys.py::test_config_budget_exhaustion_keeps_symbol_spans).
    """
    found_at: dict[str, list[tuple[int, int]]] = {}
    spent = 0
    try:
        for key in sorted(config_keys):
            out = run(
                _grep_args(sha, key),
                timeout=min(GIT_TIMEOUT_S, left()),
                max_output=allowance - spent,
            )
            found = _parse_grep(out, sha, still_in_time)
            spent += len(out.stdout)
            for i, (path, ln) in enumerate(found):
                if i % 4096 == 0:
                    still_in_time()
                if not eligible(path):
                    continue
                if any(s <= ln <= e for s, e in changed.get(path, ())):
                    continue
                if any(s <= ln <= e for s, e in hits.get(path, ())):
                    continue
                found_at.setdefault(path, []).append(_window(ln))
        reqs = [
            at.SpanRequest(source_id, p, s, e, at.Priority.CALLER, note="kind=config_key")
            for p, rs in found_at.items()
            for s, e in _merge(rs)
        ]
        still_in_time()
    except _BudgetError:
        notes.append(at.NotAttached(f"{source_id}:config keys", "config_search_budget"))
        return []
    return reqs
