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
- Ranges are merged per file and blobs are read once per path. No cap on names or hits: the
  1a fitting bounds the prompt.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer.repo_read import GitRunner

CONTEXT_LINES = 20
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")
_REMOVED_DEF_RE = re.compile(r"^\s*(?:async\s+def|def|class)\s+([A-Za-z_][A-Za-z0-9_]*)")


class GatherError(Exception):
    """A real git failure while selecting; the caller falls back to ``gather_failed``."""


@dataclass
class FileChange:
    path: str
    added: set[int] = field(default_factory=set)
    #: ``b`` means "between head lines b and b+1" (0 = before line 1).
    boundaries: set[int] = field(default_factory=set)
    removed_names: set[str] = field(default_factory=set)


def _head_path(line: str) -> str | None:
    rest = line[4:].rstrip("\n")
    if rest == "/dev/null":
        return None
    return rest[2:] if rest.startswith("b/") else rest


def parse_changes(diff_text: str) -> list[FileChange]:
    """Changed head lines, deletion boundaries and removed definition names, per head path."""
    files: list[FileChange] = []
    cur: FileChange | None = None
    removed_names: set[str] = set()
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
            old_left = new_left = 0
            continue
        if old_left == 0 and new_left == 0:
            if line.startswith("+++ "):
                path = _head_path(line)
                cur = FileChange(path) if path is not None else None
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
            m2 = _REMOVED_DEF_RE.match(text)
            if m2:
                removed_names.add(m2.group(1))
            if pending is None:
                pending = new_no - 1
            continue
        settle(tag == "+")
        if tag == "+":
            new_left -= 1
            if cur is not None:
                cur.added.add(new_no)
            new_no += 1
        else:
            old_left -= 1
            new_left -= 1
            new_no += 1
        if old_left == 0 and new_left == 0:
            settle(False)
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
    out = run(["grep", "-n", "-z", "-w", "-F", "-e", name, sha])
    if out.returncode == 1:
        return []
    if out.returncode != 0:
        raise GatherError(f"git grep exit={out.returncode}")
    hits: list[tuple[str, int]] = []
    prefix = f"{sha}:".encode()
    for rec in out.stdout.split(b"\n"):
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
    run: GitRunner,
    eligible: Callable[[str], bool],
    source_id: str = "head",
) -> list[at.SpanRequest]:
    """The span requests for the PR, changed units first, then search hits."""
    cache: dict[str, list[str] | None] = {}

    def lines_of(path: str) -> list[str] | None:
        if path not in cache:
            cache[path] = read_lines(path)
        return cache[path]

    names: set[str] = set()
    per_file: dict[str, list[tuple[int, int]]] = {}
    for fc in parse_changes(diff_text):
        if not eligible(fc.path):
            continue
        names |= fc.removed_names
        per_file.setdefault(fc.path, []).extend(_select_file(fc, lines_of(fc.path), names))
    changed = {p: _merge(r) for p, r in per_file.items()}
    hits: dict[str, list[tuple[int, int]]] = {}
    for name in sorted(names):
        for path, ln in grep_name(run, sha, name):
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
    return reqs
