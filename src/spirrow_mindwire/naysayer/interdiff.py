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
not read. Anything that cannot be built returns ``None`` with a reason, and the caller reviews the
whole PR instead (never a narrower scope on a guess).
"""

from __future__ import annotations

import asyncio
import difflib
import subprocess
import tempfile
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from pathlib import Path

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
    header = f"diff --git a/{path} b/{path}\n"
    if before is None:
        header += "new file mode 100644\n"
    elif after is None:
        header += "deleted file mode 100644\n"
    return header + body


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
    return Interdiff("".join(sections), files=len(union))


__all__ = [
    "MAX_INTERDIFF_FILES",
    "Interdiff",
    "build_interdiff",
    "merge3",
    "unified_file_diff",
]
