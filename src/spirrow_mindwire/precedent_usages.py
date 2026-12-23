"""PR-4 D4-3: send ``PRECEDENT:`` citations from the decision log to magickit's B-7 receiver.

Thread T-discretion-precedents-inject-into-role-turns, requirement 5 (Fermi msg-11544). Design:
Bohr msg-13225 D4-3 as changed by msg-13228; Einstein rounds 10-11. magickit's receiving side is
B-7 (magickit msg-2314 / msg-2558): ``POST /v1/precedents/usages`` with
``{project, thread_id, msg_id, author, precedent_id, version, precedents_hash}``, idempotent on
``(project, thread_id, msg_id, precedent_id, version)``; the same record again is 200 with
``replayed=true``, a different record under the same key is 409.

What this module owns:

* **The record.** Built from one ``tier_c_decisions_log.jsonl`` row that carries a citation from
  a proposer or implementer. ``version`` is the one written in the citation itself
  (``PRECEDENT: <id>@v<n>``, the row's ``precedent_version``), never looked up at send time, so a
  precedent revised after the turn is still recorded as the version the role applied (Einstein
  round 11, advisory 2). A row with no ``project``, no version or no ``msg_id`` cannot carry
  B-7's key; it is skipped and counted, never sent.
* **The cursor.** A byte offset into the log, saved before and after every POST and when the
  pass ends. It only
  says how far the log has been read; the record's identity is B-7's key. A stop between
  magickit's accept and the cursor save resends that record, which magickit answers ``replayed``.
* **Failures.** A 2xx (``replayed`` included) is success. A 400 or 409 rejects that one record:
  it is logged and the cursor moves past it. Anything else — 401, 403, 429, 5xx, a timeout or a
  transport error — stops the batch with the cursor left on that record, so it is sent again
  next time. Pinned in ``tests/test_precedent_usages.py``.

Reader and surface (OBL-CHATROOM-PRODUCER-READER-SURFACE): this module posts into no chatroom
thread. Its reader is magickit's B-7 aggregation; its own trail is the logger and the
:class:`SendReport` its caller logs.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)

USAGES_PATH = "/v1/precedents/usages"
#: PR-4 D4-4: the sender's switch. Only the exact value ``on`` (any case, trimmed) turns it on.
ENV_SWITCH = "MINDWIRE_PRECEDENT_USAGES_SEND"
#: magickit's base URL, the same one the decision-material PUT and the stops board use.
ENV_BASE_URL = "MINDWIRE_DECISION_DASHBOARD_URL"
CURSOR_FILENAME = "precedent_usages_cursor.json"
#: The roles whose citations are usages. A naysayer citation is a violation row, not a usage.
_USAGE_ROLES = frozenset({"proposer", "implementer"})
#: B-7 rejects this one record for good: move past it.
_RECORD_REJECTED = frozenset({400, 409})


class UsageTransportError(Exception):
    """The POST did not get an HTTP answer (timeout, refused connection, DNS, TLS)."""


#: ``post(body) -> (status, parsed_json_or_None)``; raises :class:`UsageTransportError`.
Poster = Callable[[Mapping[str, Any]], tuple[int, Any]]


@dataclass
class SendReport:
    sent: int = 0
    replayed: int = 0
    rejected: int = 0
    unsendable: int = 0
    stopped: str | None = None
    rejections: list[str] = field(default_factory=list)


def usage_record(row: Mapping[str, Any]) -> dict[str, Any] | None:
    """B-7's body for ``row``, or ``None`` when the row is not a sendable usage."""
    if row.get("author_role") not in _USAGE_ROLES:
        return None
    pid = row.get("precedent_id")
    if not isinstance(pid, str) or not pid:
        return None
    version = row.get("precedent_version")
    project = row.get("project")
    msg_id = row.get("msg_id")
    thread = row.get("thread")
    if isinstance(version, bool) or not isinstance(version, int):
        return None
    if not all(isinstance(v, str) and v for v in (project, msg_id, thread)):
        return None
    return {
        "project": project,
        "thread_id": thread,
        "msg_id": msg_id,
        "author": row.get("author"),
        "precedent_id": pid,
        "version": version,
        "precedents_hash": row.get("precedents_hash"),
    }


def _is_citation_row(row: Mapping[str, Any]) -> bool:
    return row.get("author_role") in _USAGE_ROLES and "precedent_citation" in row


#: The send pass's single-consumer lock (PR #736 gate round 1, Obj-1-3). Never deleted.
LOCK_FILENAME = "precedent_usages.lock"

#: A POST is not started with less than this left before the deadline.
_MIN_POST_S = 1.0


def read_cursor(path: Path) -> int:
    """The saved offset; 0 (replay from the top) when absent or unreadable.

    Replay is safe because B-7 answers a resend with ``replayed``
    (tests/test_precedent_usages.py::test_unreadable_cursor_replays_from_the_top).
    """
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    offset = loaded.get("offset", 0) if isinstance(loaded, Mapping) else 0
    return offset if isinstance(offset, int) and offset >= 0 else 0


def write_cursor(path: Path, offset: int) -> None:
    """Atomic replace through a private temporary file in the same directory."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=path.name + ".", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps({"offset": offset}))
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


def send_pending(
    log_path: Path,
    cursor_path: Path,
    post: Poster,
    *,
    max_records: int = 200,
    deadline: float | None = None,
    cancel: threading.Event | None = None,
) -> SendReport:
    """Send the citations written after the cursor, at most ``max_records`` POSTs per call.

    ``deadline`` (a ``time.monotonic()`` value) and ``cancel`` are checked before the log is
    opened and at the start of every line, skipped lines included: once either has passed, no
    further line is read and no POST starts, and the cursor records only the lines handled
    before that (tests/test_precedent_usages.py::test_no_post_starts_after_cancel_or_deadline,
    tests/test_precedent_usages.py::test_already_cancelled_backlog_reads_nothing). A POST
    already accepted still moves the cursor past its record. The log is read one line at a
    time from the cursor, so a long backlog is never held in memory at once.
    """
    report = SendReport()

    def _stop() -> str | None:
        if cancel is not None and cancel.is_set():
            return "cancelled"
        if deadline is not None and deadline - time.monotonic() < _MIN_POST_S:
            return "deadline"
        return None

    stop = _stop()
    if stop is not None:
        report.stopped = stop
        return report
    saved = read_cursor(cursor_path)
    offset = saved
    posts = 0
    try:
        size = log_path.stat().st_size
        if offset > size:
            # The log is shorter than the cursor (replaced or truncated): start again from the
            # top; B-7's key makes the resends ``replayed``.
            offset = 0
        handle = log_path.open("rb")
    except FileNotFoundError:
        return report
    try:
        with handle:
            handle.seek(offset)
            while True:
                stop = _stop()
                if stop is not None:
                    report.stopped = stop
                    break
                line = handle.readline()
                if not line.endswith(b"\n"):
                    break  # end of the log, or a line still being written
                next_offset = offset + len(line)
                try:
                    row = json.loads(line)
                except ValueError:
                    row = None
                if not isinstance(row, Mapping) or not _is_citation_row(row):
                    offset = next_offset
                    continue
                body = usage_record(row)
                if body is None:
                    report.unsendable += 1
                    offset = next_offset
                    continue
                if posts >= max_records:
                    report.stopped = "batch limit"
                    break
                if offset != saved:
                    # Skipped lines are saved once, before the POST, not one write per line.
                    write_cursor(cursor_path, offset)
                    saved = offset
                posts += 1
                try:
                    status, answer = post(body)
                except UsageTransportError as exc:
                    report.stopped = f"transport: {exc}"
                    break
                if 200 <= status < 300:
                    if isinstance(answer, Mapping) and answer.get("replayed") is True:
                        report.replayed += 1
                    else:
                        report.sent += 1
                elif status in _RECORD_REJECTED:
                    report.rejected += 1
                    report.rejections.append(
                        f"{body['msg_id']} {body['precedent_id']}: HTTP {status}"
                    )
                    logger.warning(
                        "precedent usage rejected (HTTP %s): %s %s@v%s",
                        status,
                        body["msg_id"],
                        body["precedent_id"],
                        body["version"],
                    )
                else:
                    report.stopped = f"HTTP {status}"
                    break
                offset = next_offset
                write_cursor(cursor_path, offset)
                saved = offset
    finally:
        if offset != saved:
            write_cursor(cursor_path, offset)
    return report


def http_poster(
    base_url: str,
    *,
    timeout: float = 20.0,
    deadline: float | None = None,
    transport: Any = None,
) -> Poster:
    """POST to ``<base_url>/v1/precedents/usages``, direct to the tailnet host (no proxy).

    httpx's own timeout applies to each network operation, not to the request as a whole, so
    the whole request — connect, send and the full response body — runs under one
    ``asyncio.wait_for`` of ``timeout``, cut to the time left before ``deadline``. Past it the
    request is cancelled, its connection closed, and the POST is a transport error
    (tests/test_precedent_usages.py::test_http_poster_cuts_a_trickling_response_at_the_deadline).
    ``transport`` is for tests only.
    """
    import asyncio

    import httpx

    url = base_url.rstrip("/") + USAGES_PATH

    async def _post(body: Mapping[str, Any], limit: float) -> tuple[int, bytes]:
        # trust_env=False: never through HTTPS_PROXY / the notification proxy (as board.py).
        async with httpx.AsyncClient(timeout=limit, trust_env=False, transport=transport) as client:
            response = await asyncio.wait_for(client.post(url, json=dict(body)), limit)
            return response.status_code, response.content

    def post(body: Mapping[str, Any]) -> tuple[int, Any]:
        limit = timeout
        if deadline is not None:
            limit = max(0.1, min(timeout, deadline - time.monotonic()))
        try:
            status, content = asyncio.run(_post(body, limit))
        except httpx.HTTPError as exc:
            raise UsageTransportError(type(exc).__name__) from exc
        except TimeoutError as exc:
            raise UsageTransportError(f"timed out after {limit:.1f}s") from exc
        try:
            answer: Any = json.loads(content)
        except ValueError:
            answer = None
        return status, answer

    return post


def send_if_enabled(
    state_dir: Path,
    *,
    environ: Mapping[str, str] | None = None,
    poster: Poster | None = None,
    deadline: float | None = None,
    cancel: threading.Event | None = None,
) -> SendReport | None:
    """One send pass when the switch is on; ``None`` (nothing read, nothing sent) when off.

    Off by default (tests/test_precedent_usages.py::test_switch_off_sends_nothing). An unset
    base URL is a stopped report, not an exception.
    """
    env = os.environ if environ is None else environ
    if env.get(ENV_SWITCH, "").strip().casefold() != "on":
        return None
    if poster is None:
        base_url = env.get(ENV_BASE_URL, "").strip()
        if not base_url:
            return SendReport(stopped=f"{ENV_BASE_URL} unset")
        poster = http_poster(base_url, deadline=deadline)
    # One consumer at a time across processes: the log and cursor are shared by every
    # project's conductor (tests/test_precedent_usages.py::test_second_pass_skips_while_locked).
    from .stall_ledger.lock import LedgerLock

    lock = LedgerLock(state_dir / LOCK_FILENAME)
    if not lock.acquire({"pid": os.getpid(), "started_at": time.time()}):
        return SendReport(stopped="locked")
    try:
        return send_pending(
            state_dir / "tier_c_decisions_log.jsonl",
            state_dir / CURSOR_FILENAME,
            poster,
            deadline=deadline,
            cancel=cancel,
        )
    finally:
        lock.release({"released_at": time.time()})
