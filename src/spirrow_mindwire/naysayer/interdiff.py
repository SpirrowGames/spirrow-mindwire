"""The change since the previous review, as the difference of two PR diffs (an interdiff).

Thread ``T-magickit-conditional-task-update-atomic-append-blocked-by-release`` (spirrow-magickit
PR #131). The round-2+ delta used to be the commit range ``prev..head``. After the author took
main in with a merge commit, that range carried every change main had made since the previous
review — 17 files for a 3-file PR — and the gate reviewed them as the PR's own change.

Here the delta is the difference between

* the previous PR diff, ``merge-base(prev) → prev``, and
* this PR diff, ``merge-base(head) → head``.

It is built one file at a time from file contents (the gate has the GitHub API and no clone).
For a file the previous PR diff touched, the previous PR's version is carried onto this base:

* the base did not change the file → the previous head's version is that version as it stands;
* the base changed it → a three-way merge (``git merge-file``) of the previous PR's change onto
  the new base. A conflict, or a side where the file is absent, means the patch does not apply.

A file only one of the two PR diffs touched contributes its own side; a file neither touched is
not read.

File contents carry no mode and no file type. :func:`special_changes` compares the two PR
diffs' per-file metadata (mode lines, the mode on ``index`` lines, binary markers); when a file
that is not a plain ``100644`` text file reads differently in the two, or is binary in either,
the interdiff could not show that change, and the caller reviews the whole PR (PR #651 gate
round 1, Obj 4; T-pr-gate-cap-final-closure-check v13 §2(a)).

Anything that cannot be built returns ``None`` with a reason, and the caller reviews the whole PR
instead (never a narrower scope on a guess).
"""

from __future__ import annotations

import asyncio
import difflib
import re
import subprocess
import tempfile
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

from .naysayer_ignore import split_diff_by_file

# Reading a file at a ref is one API call; four refs per file at most. Past this many files the
# interdiff is not worth its calls, and the whole PR is reviewed instead.
MAX_INTERDIFF_FILES = 60

ReadAt = Callable[[str, str], Awaitable[str | None]]


@dataclass(frozen=True)
class Interdiff:
    """``text`` is the unified interdiff; ``None`` with ``reason`` when it could not be built."""

    text: str | None
    reason: str = ""
    files: int = 0
    #: Every path whose L and H versions the text compares (the union of both PR diffs' paths).
    #: Empty when the text could not be built. The final check requires every file changed in
    #: ``L...H`` to be in here (T-pr-gate-cap-final-closure-check v5 §5).
    examined: frozenset[str] = frozenset()


def _lines(text: str | None) -> list[str]:
    if text is None:
        return []
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith(("\n", "\r")):
        lines[-1] += "\n\\ No newline at end of file\n"
    return lines


def unified_file_diff(path: str, before: str | None, after: str | None) -> str:
    """A ``diff --git`` section from ``before`` to ``after`` (``None`` = the file is absent)."""
    if before == after:
        return ""
    body = "".join(
        difflib.unified_diff(
            _lines(before),
            _lines(after),
            fromfile=f"a/{path}" if before is not None else "/dev/null",
            tofile=f"b/{path}" if after is not None else "/dev/null",
            n=3,
        )
    )
    # No mode lines: the contents read here carry no mode, and :func:`special_changes`
    # sends any mode change to a whole review instead.
    return f"diff --git a/{path} b/{path}\n" + body


_INDEX_MODE_RE = re.compile(r"^index [0-9a-f]+\.\.[0-9a-f]+ (?P<mode>\d{6})$")
_MODE_LINE_PREFIXES = ("old mode ", "new mode ", "new file mode ", "deleted file mode ")
_PLAIN_MODE = "100644"


def _metadata(diff: str) -> dict[str, tuple[str, ...]]:
    """Per path: the section's mode facts and binary markers, blob hashes left out."""
    out: dict[str, tuple[str, ...]] = {}
    for section in split_diff_by_file(diff):
        if not section.text.startswith("diff --git ") or not section.paths:
            continue
        facts: list[str] = []
        for line in section.text.splitlines()[1:]:
            if line.startswith("@@"):
                break
            if line.startswith(_MODE_LINE_PREFIXES):
                facts.append(line)
            elif (m := _INDEX_MODE_RE.match(line)) is not None:
                facts.append(f"mode {m.group('mode')}")
            elif line.startswith("Binary files") or line == "GIT binary patch":
                facts.append("binary")
        for path in section.paths:
            out[path] = tuple(facts)
    return out


def _is_special(facts: tuple[str, ...]) -> bool:
    return any(
        fact == "binary" or fact.startswith(("old mode ", "new mode ")) or _PLAIN_MODE not in fact
        for fact in facts
    )


def special_changes(prev_pr_diff: str, now_pr_diff: str) -> tuple[str, ...]:
    """Paths the interdiff of contents cannot stand for. Empty means it can.

    Two kinds: (1) a path whose mode / type / binary facts differ between the two PR diffs and
    are not all plain ``100644`` text (PR #651 gate round 1, Obj 4); (2) a path that is binary in
    EITHER PR diff, even with identical facts on both sides (T-pr-gate-cap-final-closure-check
    v13 §2(a), Latchkey#19: binary bytes read as text reached the prompt). Kind (2) is wider than
    "binary changed in L→H": a binary the PR added in round 1 and never touched again still sends
    every later delta to a whole review / a human, because nothing here proves the two blobs
    equal. Pinned by
    tests/test_pr_scope_interdiff.py::test_special_changes_flags_binary_on_both_sides.
    """
    then, now = _metadata(prev_pr_diff), _metadata(now_pr_diff)
    flagged = []
    for path in sorted(set(then) | set(now)):
        a, b = then.get(path, ()), now.get(path, ())
        binary = "binary" in a or "binary" in b
        if binary or (a != b and (_is_special(a) or _is_special(b))):
            flagged.append(path)
    return tuple(flagged)


def _merge3_sync(base: str, ours: str, theirs: str) -> str | None:
    with tempfile.TemporaryDirectory(prefix="mw-interdiff-") as tmp:
        files = []
        for name, content in (("ours", ours), ("base", base), ("theirs", theirs)):
            file = Path(tmp) / name
            file.write_bytes(content.encode("utf-8", "surrogateescape"))
            files.append(str(file))
        result = subprocess.run(
            ["git", "merge-file", "-p", "--quiet", *files],
            capture_output=True,
            check=False,
            timeout=30,
        )
    if result.returncode != 0:  # >0: that many conflicts; <0: git failed
        return None
    return result.stdout.decode("utf-8", "surrogateescape")


async def merge3(base: str, ours: str, theirs: str) -> str | None:
    """``theirs``'s change from ``base`` applied onto ``ours``; ``None`` on any conflict.

    Raises ``OSError`` (``git`` missing) and ``subprocess.TimeoutExpired`` to the caller, which
    reads both as "could not apply".
    """
    return await asyncio.to_thread(_merge3_sync, base, ours, theirs)


async def build_interdiff(
    read_at: ReadAt,
    *,
    prev_base: str,
    prev_head: str,
    now_base: str,
    now_head: str,
    prev_paths: Iterable[str],
    now_paths: Iterable[str],
    max_files: int = MAX_INTERDIFF_FILES,
) -> Interdiff:
    """The interdiff of two PR diffs. ``read_at(path, ref)`` is ``None`` for an absent file.

    ``read_at`` errors propagate: the caller decides that a read it could not make means a whole
    review. Paths are visited in sorted order so the text is deterministic.
    """
    in_prev, in_now = frozenset(prev_paths), frozenset(now_paths)
    union = sorted(in_prev | in_now)
    if len(union) > max_files:
        return Interdiff(None, f"too-many-files ({len(union)} > {max_files})")
    sections: list[str] = []
    for path in union:
        now_base_text = await read_at(path, now_base)
        if path in in_prev:
            prev_base_text = (
                now_base_text if prev_base == now_base else await read_at(path, prev_base)
            )
            prev_text = await read_at(path, prev_head)
            if prev_base_text == now_base_text:
                carried = prev_text
            elif prev_base_text is None or now_base_text is None or prev_text is None:
                return Interdiff(None, f"patch-does-not-apply ({path})")
            else:
                try:
                    merged = await merge3(prev_base_text, now_base_text, prev_text)
                except (OSError, subprocess.SubprocessError) as exc:
                    return Interdiff(None, f"merge-unavailable ({type(exc).__name__})")
                if merged is None:
                    return Interdiff(None, f"patch-does-not-apply ({path})")
                carried = merged
        else:
            carried = now_base_text
        head_text = await read_at(path, now_head) if path in in_now else now_base_text
        sections.append(unified_file_diff(path, carried, head_text))
    return Interdiff("".join(sections), files=len(union), examined=frozenset(union))


__all__ = [
    "MAX_INTERDIFF_FILES",
    "Interdiff",
    "build_interdiff",
    "merge3",
    "special_changes",
    "unified_file_diff",
]
