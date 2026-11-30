"""mindwire's client for Lexora's parse API, ``POST /v1/syntax/units`` (design v3.9-v3.12).

This module is the client side of the contract. The Lexora server (PR-1) is built in the
spirrow-lexora lane and cites this file.

Contract
--------
Request body (JSON, UTF-8)::

    {"repo": str, "head_sha": str,
     "files": [{"path": str, "blob_sha": str, "content": str,
                "anchors": [{"start": int, "end": int} | {"gap_after": int}, ...]}]}

- ``content`` is the head file text that mindwire fetched and checked against the compare's
  blob sha (v3.1 §3). The server never fetches anything; ``repo`` and ``head_sha`` are for its log.
- An anchor ``{"start", "end"}`` is a 1-based inclusive run of head lines holding ``+`` lines; an
  anchor ``{"gap_after": k}`` is a deletion-only region sitting between head lines ``k`` and
  ``k+1`` (``k = 0`` is before the first line).

Response body (200)::

    {"files": [{"path": str, "blob_sha": str, "status": "ok" | "unparsed" | "no_grammar",
                "ranges": [{"start": int, "end": int, "heading": str}, ...]}],
     "grammar_versions": {lang: version}}

- ``ranges`` is the selected set S after closure and check C (v3.2), as disjoint 1-based inclusive
  head-line ranges in ascending order; ``heading`` is the chain of enclosing classes/functions for
  the ``@@`` line. An anchor that needs no context (D-A') contributes no range.
- ``blob_sha`` is echoed back, recomputed from the content the server received.

Limits
------
PARSE-CAP (content) and BODY-CAP (serialized HTTP body) are independent (v3.12)::

    each file   : content <= 1 MiB (UTF-8)    -> over it: not sent, ``unparsed`` locally
    each request: content <= 8 MiB, <= 200 files, serialized JSON body <= 12 MiB

Requests are split so both hold, measured on the exact bytes that are sent.

Failures
--------
503 (queue full), 413 (body too large), any other non-200, a timeout, a dropped connection, or a
response that is not the contract's shape: every file in that request is ``unparsed`` (sent whole,
then E-2). A file missing from a 200 response, or echoed with a different blob sha, or with
out-of-range lines, is ``unparsed`` on its own. Nothing here raises for a server fault; the
fallback is always the whole file, which the caller builds from content it already holds.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import httpx

from spirrow_mindwire.lexora.client import lexora_url

logger = logging.getLogger(__name__)

SYNTAX_UNITS_PATH = "/v1/syntax/units"

MIB = 1024 * 1024
PARSE_CAP_FILE_BYTES = 1 * MIB
PARSE_CAP_REQUEST_BYTES = 8 * MIB
PARSE_CAP_REQUEST_FILES = 200
BODY_CAP_BYTES = 12 * MIB

# The server's deadline is 30 s from receipt, waiting time included (v3.11 WORKER). The client
# waits a little longer so a server-side ``unparsed`` answer can still arrive.
DEFAULT_TIMEOUT_SECONDS = 40.0


class FileStatus(StrEnum):
    OK = "ok"
    UNPARSED = "unparsed"
    NO_GRAMMAR = "no_grammar"


@dataclass(frozen=True)
class Anchor:
    """A change region's position on the head side (v3.1 §2 step 1)."""

    start: int = 0
    end: int = 0
    gap_after: int | None = None

    def to_json(self) -> dict[str, int]:
        if self.gap_after is not None:
            return {"gap_after": self.gap_after}
        return {"start": self.start, "end": self.end}


@dataclass(frozen=True)
class ParseFile:
    path: str
    blob_sha: str
    content: str
    anchors: tuple[Anchor, ...]

    def to_json(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "blob_sha": self.blob_sha,
            "content": self.content,
            "anchors": [a.to_json() for a in self.anchors],
        }

    @property
    def content_bytes(self) -> int:
        return len(self.content.encode("utf-8"))

    @property
    def line_count(self) -> int:
        # Lines as git counts them: split on LF only (``str.splitlines`` also splits on VT, FS,
        # U+2028 ... and would disagree with the diff's line numbers).
        c = self.content
        return c.count("\n") + (1 if c and not c.endswith("\n") else 0)


@dataclass(frozen=True)
class UnitRange:
    start: int
    end: int
    heading: str = ""


@dataclass(frozen=True)
class FileUnits:
    """The answer for one file. ``reason`` says why a file is not ``ok`` (for the log line)."""

    path: str
    status: FileStatus
    ranges: tuple[UnitRange, ...] = ()
    reason: str = ""


def _dumps(obj: Any) -> bytes:
    # One serializer for both measuring and sending, so the measured bytes ARE the sent bytes.
    return json.dumps(obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _envelope_bytes(repo: str, head_sha: str) -> int:
    # Bytes of the request with an empty file list; each file adds its own bytes plus a comma.
    return len(_dumps({"repo": repo, "head_sha": head_sha, "files": []}))


@dataclass(frozen=True)
class ParseBatch:
    files: tuple[ParseFile, ...]
    body: bytes

    @property
    def content_bytes(self) -> int:
        return sum(f.content_bytes for f in self.files)


def plan_batches(
    files: Sequence[ParseFile],
    *,
    repo: str,
    head_sha: str,
    file_cap: int = PARSE_CAP_FILE_BYTES,
    request_cap: int = PARSE_CAP_REQUEST_BYTES,
    request_files: int = PARSE_CAP_REQUEST_FILES,
    body_cap: int = BODY_CAP_BYTES,
) -> tuple[list[ParseBatch], list[FileUnits]]:
    """Split ``files`` into requests that satisfy PARSE-CAP and BODY-CAP.

    Returns the batches (each with the exact body to send) and the files decided locally as
    ``unparsed`` because they are over the per-file content cap (or, defensively, would not fit
    the body cap even alone). Every input file appears exactly once across the two lists
    (``tests/test_gate_input_syntax_client.py::test_capacity_every_file_sent_once_within_both_limits``).
    """
    local: list[FileUnits] = []
    batches: list[ParseBatch] = []
    envelope = _envelope_bytes(repo, head_sha)
    current: list[ParseFile] = []
    current_content = 0
    current_body = envelope

    def flush() -> None:
        nonlocal current, current_content, current_body
        if current:
            body = _dumps(
                {"repo": repo, "head_sha": head_sha, "files": [f.to_json() for f in current]}
            )
            # By construction; kept as a hard check because the limit is the contract.
            if len(body) != current_body or len(body) > body_cap:
                raise AssertionError("parse batch body size drifted from its measurement")
            batches.append(ParseBatch(files=tuple(current), body=body))
        current, current_content, current_body = [], 0, envelope

    for f in files:
        size = f.content_bytes
        if size > file_cap:
            local.append(FileUnits(f.path, FileStatus.UNPARSED, reason="over-parse-cap"))
            continue
        item = len(_dumps(f.to_json()))
        if envelope + item > body_cap:
            local.append(FileUnits(f.path, FileStatus.UNPARSED, reason="over-body-cap"))
            continue
        extra = item + (1 if current else 0)
        if current and (
            len(current) + 1 > request_files
            or current_content + size > request_cap
            or current_body + extra > body_cap
        ):
            flush()
            extra = item
        current.append(f)
        current_content += size
        current_body += extra
    flush()
    return batches, local


def _parse_response(batch: ParseBatch, payload: Any) -> list[FileUnits] | None:
    """Map a 200 body to per-file answers, or ``None`` when its shape is unusable."""
    if not isinstance(payload, dict) or not isinstance(payload.get("files"), list):
        return None
    by_path: dict[str, dict[str, Any]] = {}
    for entry in payload["files"]:
        if isinstance(entry, dict) and isinstance(entry.get("path"), str):
            by_path.setdefault(entry["path"], entry)
    out: list[FileUnits] = []
    for f in batch.files:
        entry = by_path.get(f.path)
        out.append(_file_answer(f, entry))
    return out


def _file_answer(f: ParseFile, entry: dict[str, Any] | None) -> FileUnits:
    def unparsed(reason: str) -> FileUnits:
        return FileUnits(f.path, FileStatus.UNPARSED, reason=reason)

    if entry is None:
        return unparsed("missing-from-response")
    if entry.get("blob_sha") != f.blob_sha:
        return unparsed("blob-sha-mismatch")
    try:
        status = FileStatus(str(entry.get("status")))
    except ValueError:
        return unparsed("bad-status")
    if status is not FileStatus.OK:
        return FileUnits(f.path, status, reason=f"server-{status.value}")
    raw = entry.get("ranges")
    if not isinstance(raw, list):
        return unparsed("bad-ranges")
    ranges: list[UnitRange] = []
    last_end = 0
    n = f.line_count
    for r in raw:
        if not isinstance(r, dict):
            return unparsed("bad-ranges")
        start, end, heading = r.get("start"), r.get("end"), r.get("heading", "")
        if (
            not isinstance(start, int)
            or not isinstance(end, int)
            or isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(heading, str)
            or not (last_end < start <= end <= n)
        ):
            return unparsed("bad-ranges")
        ranges.append(UnitRange(start, end, heading))
        last_end = end
    return FileUnits(f.path, FileStatus.OK, tuple(ranges))


class SyntaxUnitsClient:
    """Calls ``POST /v1/syntax/units`` with the request split by :func:`plan_batches`."""

    def __init__(
        self,
        url: str | None = None,
        *,
        timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._client = httpx.AsyncClient(
            base_url=(url if url is not None else lexora_url()).rstrip("/"),
            timeout=timeout_seconds,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def units(
        self, files: Sequence[ParseFile], *, repo: str, head_sha: str
    ) -> dict[str, FileUnits]:
        """One answer per input path. Server faults become ``unparsed``; this never raises them
        (``tests/test_gate_input_syntax_client.py::test_refusals_make_every_file_unparsed``)."""
        batches, local = plan_batches(files, repo=repo, head_sha=head_sha)
        answers: dict[str, FileUnits] = {u.path: u for u in local}
        for batch in batches:
            for u in await self._send(batch):
                answers[u.path] = u
        return answers

    async def _send(self, batch: ParseBatch) -> list[FileUnits]:
        def all_unparsed(reason: str) -> list[FileUnits]:
            logger.warning(
                "syntax units: request of %d files (%d body bytes) -> unparsed (%s)",
                len(batch.files),
                len(batch.body),
                reason,
            )
            return [FileUnits(f.path, FileStatus.UNPARSED, reason=reason) for f in batch.files]

        try:
            resp = await self._client.post(
                SYNTAX_UNITS_PATH,
                content=batch.body,
                headers={"Content-Type": "application/json"},
            )
        except httpx.TimeoutException:
            return all_unparsed("timeout")
        except httpx.RequestError as e:
            return all_unparsed(f"connection: {type(e).__name__}")
        if resp.status_code != 200:
            return all_unparsed(f"http-{resp.status_code}")
        try:
            payload = resp.json()
        except ValueError:
            return all_unparsed("malformed-json")
        answers = _parse_response(batch, payload)
        if answers is None:
            return all_unparsed("bad-shape")
        return answers
