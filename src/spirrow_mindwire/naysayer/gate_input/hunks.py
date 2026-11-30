"""Rebuild the gate diff around syntactic units (design v3.1 §2 G-1⁗, v3.2, v3.9 D-A').

Input: the U=3 unified diff GitHub's compare returns, each changed file's head content (fetched
and checked by mindwire, v3.1 §3), and the selected set S per file from Lexora's parse API
(:mod:`.syntax_client`). Output: a unified diff in which

- every change region (a maximal run of ``-``/``+`` rows) is passed on exactly as GitHub gave it,
  with its old and new coordinates;
- the context lines are exactly the head lines of S that are not ``+`` lines. Nothing outside S is
  added: no 3-line context, and never a whole class unless S itself says so (D-A'). A region with
  no range in S is sent as its ``-``/``+`` rows alone;
- a file the service could not parse (``unparsed`` / ``no_grammar`` / unreachable) is sent whole:
  S is every head line;
- deleted files, binaries and header-only sections (a pure rename, a mode change) are left
  exactly as GitHub returned them (AC-3).

Old-side numbers of context lines come from the constant offset of the change regions before them
(v2 D-4(a)); the result applies with ``git apply --unidiff-zero`` and reproduces head (AC-4,
``tests/test_gate_input_hunks.py::test_units_context_only_and_whole_fallback``).
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field

from spirrow_mindwire.naysayer.gate_input.syntax_client import (
    Anchor,
    FileStatus,
    FileUnits,
    UnitRange,
)

_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_NO_EOL = "\\ No newline at end of file"


class GateInputCorrespondenceError(Exception):
    """The head content does not match the diff (blob sha, or a ``+``/context row's text).

    The widened input is never built from content that is not the reviewed head.
    """


def git_blob_sha(content: bytes) -> str:
    """Git's blob id of ``content``: ``sha1(b"blob <len>\\0" + content)``."""
    return hashlib.sha1(b"blob %d\x00" % len(content) + content, usedforsecurity=False).hexdigest()


@dataclass
class Region:
    """A maximal run of ``-``/``+`` rows, verbatim (``\\`` marker rows included)."""

    raw: list[str]
    old_start: int  # old line number of the first ``-`` row, or of the line after the gap
    new_start: int  # new line number of the first ``+`` row, or of the line after the gap
    old_len: int
    new_len: int
    plus_texts: list[str]
    source_heading: str

    @property
    def anchor(self) -> Anchor:
        if self.new_len:
            return Anchor(self.new_start, self.new_start + self.new_len - 1)
        return Anchor(gap_after=self.new_start - 1)


@dataclass
class FileDiff:
    header: list[str]
    path: str | None  # head-side path; None for a deleted file
    raw_body: list[str]  # the hunk lines as GitHub gave them
    regions: list[Region] = field(default_factory=list)
    context_rows: list[tuple[int, str]] = field(default_factory=list)  # (new line, text)

    @property
    def passthrough(self) -> bool:
        """Left as GitHub returned it: deleted, binary, or no hunks."""
        return self.path is None or not self.regions

    def text(self) -> list[str]:
        return [*self.header, *self.raw_body]


_C_ESCAPES = {
    "a": 0x07,
    "b": 0x08,
    "t": 0x09,
    "n": 0x0A,
    "v": 0x0B,
    "f": 0x0C,
    "r": 0x0D,
    '"': 0x22,
    "\\": 0x5C,
}


def header_path(spelling: str) -> str:
    """The path a ``---``/``+++`` header names, as the compare's ``files[].filename`` spells it.

    Git writes a path that needs quoting as a C-style string (``"b/a\\tb.py"``, non-ASCII bytes as
    octal escapes under the default ``core.quotePath``) and appends a tab to an unquoted path that
    contains a space. Both are undone here; ``/dev/null`` and plain paths come back unchanged.
    Pinned by ``tests/test_gate_input_hunks.py::test_quoted_and_non_ascii_paths_resolve``.
    """
    if not spelling.startswith('"'):
        return spelling[:-1] if spelling.endswith("\t") and " " in spelling else spelling
    out = bytearray()
    i = 1
    while i < len(spelling):
        c = spelling[i]
        if c == '"':
            return out.decode("utf-8", errors="surrogateescape")
        if c != "\\":
            out += c.encode("utf-8")
            i += 1
            continue
        nxt = spelling[i + 1 : i + 2]
        if nxt in _C_ESCAPES:
            out.append(_C_ESCAPES[nxt])
            i += 2
        elif re.fullmatch(r"[0-7]{3}", spelling[i + 1 : i + 4]):
            out.append(int(spelling[i + 1 : i + 4], 8))
            i += 4
        else:
            raise ValueError(f"bad escape in quoted path: {spelling[:80]!r}")
    raise ValueError(f"unterminated quoted path: {spelling[:80]!r}")


def parse_diff(text: str) -> list[FileDiff]:
    """Split a ``git diff`` / compare diff into files, hunks and change regions."""
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    files: list[FileDiff] = []
    i = 0
    while i < len(lines):
        if not lines[i].startswith("diff --git "):
            raise ValueError(f"unexpected diff line {i + 1}: {lines[i][:80]!r}")
        header = [lines[i]]
        i += 1
        while i < len(lines) and not lines[i].startswith(("@@ ", "diff --git ")):
            header.append(lines[i])
            i += 1
        path: str | None = None
        for h in header:
            if h.startswith("+++ "):
                target = header_path(h[4:])
                path = None if target == "/dev/null" else target.removeprefix("b/")
        fd = FileDiff(header=header, path=path, raw_body=[])
        while i < len(lines) and lines[i].startswith("@@ "):
            m = _HUNK_RE.match(lines[i])
            if m is None:
                raise ValueError(f"bad hunk header: {lines[i]!r}")
            fd.raw_body.append(lines[i])
            old = int(m.group(1))
            new = int(m.group(3))
            old_left = int(m.group(2)) if m.group(2) is not None else 1
            new_left = int(m.group(4)) if m.group(4) is not None else 1
            if old_left == 0:
                old += 1
            if new_left == 0:
                new += 1
            heading = m.group(5).strip()
            i += 1
            region: Region | None = None
            # Rows are counted, not pattern-matched: a row "--- x" inside a hunk is a deletion.
            while i < len(lines) and (old_left > 0 or new_left > 0 or lines[i].startswith("\\")):
                row = lines[i]
                fd.raw_body.append(row)
                kind = row[:1]
                if kind == "\\":
                    if region is not None:
                        region.raw.append(row)
                    i += 1
                    continue
                if kind in "-+":
                    if region is None:
                        region = Region([], old, new, 0, 0, [], heading)
                        fd.regions.append(region)
                    region.raw.append(row)
                    if kind == "-":
                        region.old_len += 1
                        old += 1
                        old_left -= 1
                    else:
                        region.new_len += 1
                        region.plus_texts.append(row[1:])
                        new += 1
                        new_left -= 1
                elif kind == " " or row == "":
                    region = None
                    fd.context_rows.append((new, row[1:]))
                    old += 1
                    new += 1
                    old_left -= 1
                    new_left -= 1
                else:
                    raise ValueError(f"bad hunk row: {row[:80]!r}")
                i += 1
        files.append(fd)
    return files


def head_lines(content: str) -> tuple[list[str], bool]:
    """Head lines as git counts them (split on LF only), and whether the last one ends in LF."""
    if content == "":
        return [], True
    parts = content.split("\n")
    if parts[-1] == "":
        return parts[:-1], True
    return parts, False


def check_correspondence(fd: FileDiff, content: bytes, expected_blob_sha: str) -> str:
    """Return the decoded head content after checking it against the compare and the diff."""
    actual = git_blob_sha(content)
    if not expected_blob_sha or actual != expected_blob_sha:
        raise GateInputCorrespondenceError(
            f"{fd.path}: head blob {actual} does not match compare sha {expected_blob_sha!r}"
        )
    try:
        text = content.decode("utf-8")
    except UnicodeDecodeError as e:
        raise GateInputCorrespondenceError(f"{fd.path}: head content is not UTF-8") from e
    lines, _ = head_lines(text)
    for r in fd.regions:
        for k, t in enumerate(r.plus_texts):
            n = r.new_start + k
            if n > len(lines) or lines[n - 1] != t:
                raise GateInputCorrespondenceError(f"{fd.path}: '+' row at {n} is not head")
    for n, t in fd.context_rows:
        if n > len(lines) or lines[n - 1] != t:
            raise GateInputCorrespondenceError(f"{fd.path}: context row at {n} is not head")
    return text


@dataclass(frozen=True)
class FileOutcome:
    path: str
    mode: str  # "units" | "whole" | "passthrough"
    reason: str = ""
    units: int = 0


def widen_file(
    fd: FileDiff, head_text: str, answer: FileUnits | None
) -> tuple[list[str], FileOutcome]:
    """The file's widened diff lines. ``answer`` None or not ``ok`` → whole file."""
    assert fd.path is not None
    lines, ends_with_lf = head_lines(head_text)
    n_lines = len(lines)
    ranges: Sequence[UnitRange]
    if answer is not None and answer.status is FileStatus.OK:
        ranges = answer.ranges
        outcome = FileOutcome(fd.path, "units", units=len(ranges))
    else:
        reason = "service-unavailable" if answer is None else (answer.reason or answer.status)
        ranges = [UnitRange(1, n_lines)] if n_lines else []
        outcome = FileOutcome(fd.path, "whole", reason=str(reason))

    plus: set[int] = set()
    for r in fd.regions:
        plus.update(range(r.new_start, r.new_start + r.new_len))
    selected: set[int] = set()
    for u in ranges:
        selected.update(range(max(1, u.start), min(u.end, n_lines) + 1))
    context = sorted(selected - plus)

    # Items along the new side: (new_start, order, new_end, old_start, old_end, payload).
    regions = sorted(fd.regions, key=lambda r: r.new_start)
    items: list[tuple[int, int, int, int, int, object]] = []
    for r in regions:
        items.append(
            (
                r.new_start,
                0,
                r.new_start + r.new_len,
                r.old_start,
                r.old_start + r.old_len,
                r,
            )
        )
    shift = 0
    ri = 0
    for h in context:
        while ri < len(regions) and regions[ri].new_start <= h:
            shift += regions[ri].new_len - regions[ri].old_len
            ri += 1
        old = h - shift
        items.append((h, 1, h + 1, old, old + 1, h))
    items.sort(key=lambda t: (t[0], t[1]))

    def heading_for(first_new: int, region_heading: str) -> str:
        for u in ranges:
            if u.start <= first_new <= u.end and u.heading:
                return u.heading
        return region_heading

    out = list(fd.header)
    group: list[tuple[int, int, int, int, int, object]] = []

    def flush() -> None:
        if not group:
            return
        ns, ne = group[0][0], group[-1][2]
        os_, oe = group[0][3], group[-1][4]
        first_region = next((p for *_, p in group if isinstance(p, Region)), None)
        heading = heading_for(ns, first_region.source_heading if first_region else "")
        ol, nl = oe - os_, ne - ns
        out.append(
            f"@@ -{os_ if ol else os_ - 1},{ol} +{ns if nl else ns - 1},{nl} @@"
            + (f" {heading}" if heading else "")
        )
        for *_, p in group:
            if isinstance(p, Region):
                out.extend(p.raw)
            else:
                assert isinstance(p, int)
                out.append(" " + lines[p - 1])
                if p == n_lines and not ends_with_lf:
                    out.append(_NO_EOL)
        group.clear()

    for it in items:
        if group and not (group[-1][2] == it[0] and group[-1][4] == it[3]):
            flush()
        group.append(it)
    flush()
    return out, outcome


@dataclass(frozen=True)
class HeadFile:
    content: bytes
    blob_sha: str


@dataclass(frozen=True)
class WidenedDiff:
    text: str
    raw_chars: int
    files: tuple[FileOutcome, ...]

    @property
    def whole_file_fallbacks(self) -> list[FileOutcome]:
        return [f for f in self.files if f.mode == "whole"]


def files_needing_units(files: Iterable[FileDiff]) -> list[FileDiff]:
    return [f for f in files if not f.passthrough]


def build_widened_diff(
    raw_diff: str,
    heads: Mapping[str, HeadFile],
    answers: Mapping[str, FileUnits] | None,
) -> WidenedDiff:
    """Assemble the widened diff. ``answers`` None means the parse service was unreachable."""
    out: list[str] = []
    outcomes: list[FileOutcome] = []
    for fd in parse_diff(raw_diff):
        if fd.passthrough:
            out.extend(fd.text())
            outcomes.append(FileOutcome(fd.path or "(deleted)", "passthrough"))
            continue
        assert fd.path is not None
        head = heads.get(fd.path)
        if head is None:
            raise GateInputCorrespondenceError(f"{fd.path}: no head content")
        text = check_correspondence(fd, head.content, head.blob_sha)
        answer = None if answers is None else answers.get(fd.path)
        if answers is not None and answer is None:
            answer = FileUnits(fd.path, FileStatus.UNPARSED, reason="not-requested")
        lines, outcome = widen_file(fd, text, answer)
        out.extend(lines)
        outcomes.append(outcome)
    text_out = "\n".join(out) + ("\n" if out else "")
    return WidenedDiff(text=text_out, raw_chars=len(raw_diff), files=tuple(outcomes))
