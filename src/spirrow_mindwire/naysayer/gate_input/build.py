"""Fetch, check, parse and assemble the widened gate input for one PR (design v3.1 §3).

mindwire fetches each changed file's head blob by the sha the compare reports, so the content and
the compare are tied structurally (and :func:`.hunks.check_correspondence` re-checks the hash and
every ``+``/context row). The parse service only sees content mindwire sent it; it never fetches.
"""

from __future__ import annotations

import logging
from typing import Protocol

from spirrow_mindwire.naysayer.gate_input.hunks import (
    GateInputCorrespondenceError,
    HeadFile,
    WidenedDiff,
    build_widened_diff,
    files_needing_units,
    head_lines,
    parse_diff,
)
from spirrow_mindwire.naysayer.gate_input.syntax_client import ParseFile, SyntaxUnitsClient

logger = logging.getLogger(__name__)


class HeadBlobSource(Protocol):
    async def fetch_compare_blob_shas(
        self, owner: str, repo: str, base_ref: str, head_sha: str
    ) -> dict[str, str]: ...

    async def fetch_blob_bytes(self, owner: str, repo: str, sha: str) -> bytes: ...


async def build_widened_input(
    github: HeadBlobSource,
    syntax: SyntaxUnitsClient | None,
    *,
    owner: str,
    repo: str,
    base_ref: str,
    head_sha: str,
    raw_diff: str,
) -> WidenedDiff:
    """The widened diff for ``base_ref...head_sha``. ``syntax`` None = service unavailable
    (every changed file whole). Fetch failures and correspondence failures raise."""
    need = files_needing_units(parse_diff(raw_diff))
    heads: dict[str, HeadFile] = {}
    parse_files: list[ParseFile] = []
    if need:
        blobs = await github.fetch_compare_blob_shas(owner, repo, base_ref, head_sha)
        for fd in need:
            assert fd.path is not None
            sha = blobs.get(fd.path)
            if not sha:
                raise GateInputCorrespondenceError(f"{fd.path}: no blob sha in the compare")
            content = await github.fetch_blob_bytes(owner, repo, sha)
            heads[fd.path] = HeadFile(content, sha)
            try:
                text = content.decode("utf-8")
            except UnicodeDecodeError:
                continue  # build_widened_diff raises for it, with the path
            n = len(head_lines(text)[0])
            anchors = tuple(r.anchor for r in fd.regions)
            if all(a.gap_after is not None or a.end <= n for a in anchors):
                parse_files.append(ParseFile(fd.path, sha, text, anchors))
    answers = None
    if syntax is not None:
        answers = (
            await syntax.units(parse_files, repo=f"{owner}/{repo}", head_sha=head_sha)
            if parse_files
            else {}
        )
    widened = build_widened_diff(raw_diff, heads, answers)
    fallbacks = widened.whole_file_fallbacks
    logger.info(
        "widened gate input %s/%s %s...%s: files=%d units=%d whole=%d (%s) chars %d -> %d",
        owner,
        repo,
        base_ref,
        head_sha,
        len(widened.files),
        sum(f.units for f in widened.files),
        len(fallbacks),
        ", ".join(f"{f.path}:{f.reason}" for f in fallbacks) or "-",
        widened.raw_chars,
        len(widened.text),
    )
    return widened
