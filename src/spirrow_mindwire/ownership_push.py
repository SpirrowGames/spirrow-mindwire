"""Push PR-ownership records to magickit.

Stage B of spirrow-magickit/T-pr-page-ownership-command-not-wired.

Thread: spirrow-mindwire/T-conductor-pushes-ownership-evidence (design Bohr msg-13573 / msg-13575 /
msg-13578 / msg-13581, naysayer go Einstein on the thread's latest round). The receiver is
magickit's C1 (``src/magickit/web/ownership_records.py`` at a9e8a1d, read for msg-13580).

What this module does:

* **One record per thread** (:func:`record_from_payload`). The ruling is #704's: it calls
  :func:`~spirrow_mindwire.pr_ownership.thread_read_from_payload` and
  :func:`~spirrow_mindwire.pr_ownership.tail_evidence` and judges nothing itself. The record's
  ``msg_id`` is the tail id **of the payload that was judged**, never the listing's
  ``last_msg_id`` (msg-13575 Obj-1-4); only a skipped thread (no payload is read) is keyed by the
  listing. A payload whose tail id cannot be read yields no record and makes the scan incomplete
  (msg-13578 advisory 2 cut).
* **A full scan** (:func:`scan`) of the projects of ``sweep.json`` only
  (:func:`~spirrow_mindwire.settled_close.config.sweep_projects`, msg-13581 B3-1'). A listing
  counts as read in full only when ``len(items) < 1000`` and ``len(items) == total``
  (msg-13578 B3-2); ``total`` is counted in a separate statement, so that check does not prove
  completeness at one instant — C2's independent check does (msg-13581 advisory 4).
* **Sending** (:func:`send`). A complete scan goes as one ``PUT /v1/ownership/snapshot``; a 409
  is logged and never resent with the same body. An incomplete scan sends what it judged as
  single ``PUT``\\ s and stops at the first failure (msg-13578 advisory 3). ``outcome=kept`` is a
  200 and so a success.

Nothing here is retried and there is no ack ledger: the next full scan fills any gap
(parent thread msg-3441).
"""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final
from urllib.parse import quote

from .magickit.client import MagickitMcpError
from .pr_ownership import ToolCaller, is_skipped_thread, tail_evidence, thread_read_from_payload
from .value_objects import Role

logger = logging.getLogger(__name__)

#: The open states C1's reader enumerates (C1 ``OPEN_STATUSES``).
OPEN_STATUSES: Final[tuple[str, ...]] = ("active", "awaiting_reply", "parked")
#: Conclair's ``limit`` bound; a listing of this many rows is not read in full.
LIST_LIMIT: Final = 1000
#: C1 ``SNAPSHOT_MAX_RECORDS``: a scan with more records is not sent as a snapshot.
SNAPSHOT_MAX_RECORDS: Final = 5000
SNAPSHOT_SCHEMA: Final = 1
#: C1 ``_ID_RE``: path ids and record keys.
_ID_RE: Final = re.compile(r"[A-Za-z0-9._-]+")


class State(StrEnum):
    EVIDENCE = "evidence"
    NONE = "none"
    UNREAD = "unread"


def iso_z(value: datetime) -> str:
    """``YYYY-MM-DDTHH:MM:SS.ffffffZ`` in UTC — the shape C1's ``_ISO_Z_RE`` accepts."""
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _is_id(value: Any) -> bool:
    return isinstance(value, str) and bool(_ID_RE.fullmatch(value)) and value not in {".", ".."}


@dataclass(frozen=True)
class OwnershipRecord:
    project: str
    thread_id: str
    msg_id: str
    state: State
    read_at: str
    evidence: tuple[Mapping[str, Any], ...] = ()

    def body(self) -> dict[str, Any]:
        """The single-PUT body ``{state, read_at, evidence}``."""
        return {
            "state": self.state.value,
            "read_at": self.read_at,
            "evidence": [dict(e) for e in self.evidence],
        }

    def snapshot_row(self) -> dict[str, Any]:
        return {
            "project": self.project,
            "thread_id": self.thread_id,
            "msg_id": self.msg_id,
            **self.body(),
        }


@dataclass(frozen=True)
class Judged:
    """What reading one thread gave: a record, a clean drop, or a reason the scan is incomplete."""

    record: OwnershipRecord | None = None
    incomplete: str | None = None


def record_from_payload(
    project: str,
    thread_id: str,
    payload: Any,
    roster: Mapping[str, Role],
    read_at: str,
) -> Judged:
    """Judge one ``chatroom_get_thread`` payload with #704's functions (pure).

    * a payload #704 cannot interpret → ``unread``, keyed by the payload's own tail id; when that
      id cannot be read either, no record and ``incomplete``;
    * finished, or no messages → a clean drop (no record, scan still complete);
    * otherwise ``evidence`` when :func:`tail_evidence` names a PR, else ``none``.
    """
    read = thread_read_from_payload(project, thread_id, payload)
    if read.failed:
        tail_id = _payload_tail_id(payload)
        if tail_id is None:
            return Judged(incomplete=f"unreadable_tail_id:{project}/{thread_id}")
        return Judged(OwnershipRecord(project, thread_id, tail_id, State.UNREAD, read_at))
    if read.latest is None:
        return Judged()
    msg_id = read.latest.get("msg_id")
    if not _is_id(msg_id):
        return Judged(incomplete=f"unreadable_tail_id:{project}/{thread_id}")
    assert isinstance(msg_id, str)
    found = tail_evidence(read.latest, roster)
    if found is None:
        return Judged(OwnershipRecord(project, thread_id, msg_id, State.NONE, read_at))
    slug, route, head = found
    evidence = ({"pr": slug, "route": route.value, "evidence_head": head},)
    return Judged(OwnershipRecord(project, thread_id, msg_id, State.EVIDENCE, read_at, evidence))


def _payload_tail_id(payload: Any) -> str | None:
    messages = payload.get("messages") if isinstance(payload, dict) else None
    if not isinstance(messages, list) or not messages or not isinstance(messages[-1], dict):
        return None
    msg_id = messages[-1].get("msg_id")
    return msg_id if _is_id(msg_id) else None


@dataclass
class RequestCount:
    calls: int = 0
    bytes: int = 0


@dataclass
class ScanResult:
    scan_started_at: str
    projects: list[str]
    records: list[OwnershipRecord] = field(default_factory=list)
    incomplete: list[str] = field(default_factory=list)
    requests: dict[str, RequestCount] = field(default_factory=dict)

    @property
    def complete(self) -> bool:
        return not self.incomplete

    def snapshot_body(self) -> dict[str, Any]:
        return {
            "schema": SNAPSHOT_SCHEMA,
            "scan_started_at": self.scan_started_at,
            "records": [r.snapshot_row() for r in self.records],
        }


Clock = Callable[[], datetime]


def _now() -> datetime:
    return datetime.now(UTC)


async def _call(mcp: ToolCaller, result: ScanResult, name: str, arguments: dict[str, Any]) -> Any:
    payload = await mcp.call_tool(name, arguments)
    count = result.requests.setdefault(name, RequestCount())
    count.calls += 1
    count.bytes += len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
    return payload


async def scan(
    mcp: ToolCaller,
    projects: Iterable[str],
    load_roster: Callable[[], Mapping[str, Role]],
    *,
    clock: Clock = _now,
) -> ScanResult:
    """Judge every open thread of ``projects``.

    ``scan_started_at`` is taken **before** the roster is loaded, and every ``read_at`` is clamped
    to be no earlier than it, so C1 never refuses the snapshot as ``record_read_before_scan``.
    Transport failures (:class:`MagickitMcpError`, :class:`TimeoutError`) make no record and mark
    the scan incomplete.
    """
    started = clock()
    result = ScanResult(scan_started_at=iso_z(started), projects=sorted(set(projects)))
    if not result.projects:
        result.incomplete.append("no_projects")
        return result
    roster = load_roster()

    def read_at() -> str:
        return iso_z(max(clock(), started))

    for project in result.projects:
        try:
            listing = await _call(
                mcp,
                result,
                "chatroom_list_threads",
                {"project": project, "status_filter": list(OPEN_STATUSES), "limit": LIST_LIMIT},
            )
        except (MagickitMcpError, TimeoutError) as exc:
            result.incomplete.append(f"list_failed:{project}:{type(exc).__name__}")
            continue
        listed_at = read_at()
        items = listing.get("items") if isinstance(listing, dict) else None
        total = listing.get("total") if isinstance(listing, dict) else None
        if not isinstance(items, list):
            result.incomplete.append(f"list_malformed:{project}")
            continue
        if len(items) >= LIST_LIMIT or not isinstance(total, int) or len(items) != total:
            result.incomplete.append(f"list_not_whole:{project}:{len(items)}/{total}")
            continue
        for item in items:
            thread_id = item.get("thread_id") if isinstance(item, dict) else None
            if not _is_id(thread_id):
                result.incomplete.append(f"list_row_malformed:{project}")
                continue
            assert isinstance(thread_id, str)
            if is_skipped_thread(thread_id):
                last = item.get("last_msg_id")
                if not _is_id(last):
                    result.incomplete.append(f"unreadable_tail_id:{project}/{thread_id}")
                    continue
                assert isinstance(last, str)
                result.records.append(
                    OwnershipRecord(project, thread_id, last, State.NONE, listed_at)
                )
                continue
            try:
                payload = await _call(
                    mcp,
                    result,
                    "chatroom_get_thread",
                    {"project": project, "thread_id": thread_id, "mode": "full"},
                )
            except (MagickitMcpError, TimeoutError) as exc:
                result.incomplete.append(f"read_failed:{project}/{thread_id}:{type(exc).__name__}")
                continue
            judged = record_from_payload(project, thread_id, payload, roster, read_at())
            if judged.incomplete is not None:
                result.incomplete.append(judged.incomplete)
            if judged.record is not None:
                result.records.append(judged.record)
    if len(result.records) > SNAPSHOT_MAX_RECORDS:
        result.incomplete.append(f"too_many_records:{len(result.records)}")
    return result


@dataclass(frozen=True)
class PutResult:
    """``status`` is the HTTP status, or ``None`` when no response came back."""

    status: int | None
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.status is not None and 200 <= self.status < 300


Putter = Callable[[str, dict[str, Any]], PutResult]


def record_url(base_url: str, record: OwnershipRecord) -> str:
    parts = (record.project, record.thread_id, record.msg_id)
    return f"{base_url.rstrip('/')}/v1/ownership/" + "/".join(quote(p, safe="") for p in parts)


def snapshot_url(base_url: str) -> str:
    return f"{base_url.rstrip('/')}/v1/ownership/snapshot"


@dataclass
class SendReport:
    mode: str  # "snapshot" | "records"
    snapshot_status: int | None = None
    sent: int = 0
    stopped_after_failure: bool = False
    detail: str = ""


def put_records(
    records: Iterable[OwnershipRecord], base_url: str, putter: Putter
) -> tuple[int, PutResult | None]:
    """Single PUTs in order, stopping at the first failure. Returns ``(sent ok, first failure)``."""
    sent = 0
    for record in records:
        outcome = putter(record_url(base_url, record), record.body())
        if not outcome.ok:
            return sent, outcome
        sent += 1
    return sent, None


def send(result: ScanResult, base_url: str, putter: Putter) -> SendReport:
    """Send one scan: a snapshot when complete, else single PUTs (stop at first failure).

    A refused snapshot (409 or any non-2xx) is logged and not resent; the next scan, with a newer
    ``scan_started_at``, is the retry.
    """
    if result.complete:
        outcome = putter(snapshot_url(base_url), result.snapshot_body())
        report = SendReport("snapshot", outcome.status, len(result.records) if outcome.ok else 0)
        report.detail = outcome.detail
        if not outcome.ok:
            logger.warning(
                "ownership_push.snapshot_refused status=%s detail=%s",
                outcome.status,
                outcome.detail,
            )
        return report
    sent, failure = put_records(result.records, base_url, putter)
    report = SendReport("records", sent=sent, stopped_after_failure=failure is not None)
    if failure is not None:
        report.detail = f"{failure.status}:{failure.detail}"
        logger.warning("ownership_push.record_put_failed sent=%d detail=%s", sent, report.detail)
    return report


def http_putter(*, timeout: float = 3.0) -> Putter:
    """PUT JSON with httpx, never through a proxy (``trust_env=False``, as in stall_ledger)."""
    import httpx

    def put(url: str, body: dict[str, Any]) -> PutResult:
        try:
            with httpx.Client(timeout=timeout, trust_env=False) as client:
                response = client.put(url, json=body)
        except httpx.HTTPError as exc:
            return PutResult(None, type(exc).__name__)
        return PutResult(response.status_code, response.text[:200])

    return put


__all__ = [
    "LIST_LIMIT",
    "OPEN_STATUSES",
    "SNAPSHOT_MAX_RECORDS",
    "Judged",
    "OwnershipRecord",
    "PutResult",
    "ScanResult",
    "SendReport",
    "State",
    "http_putter",
    "iso_z",
    "put_records",
    "record_from_payload",
    "record_url",
    "scan",
    "send",
    "snapshot_url",
]
