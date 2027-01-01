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
* **A full scan** (:func:`scan`) of the projects magickit's ``GET /v1/ownership/projects``
  returns (:func:`fetch_projects`, B7: Bohr msg-15198 / msg-15200 / msg-15205, Einstein go
  msg-15201 / msg-15858). That route returns the list C1's ``enumerate_open_threads`` starts
  from, so the scan covers every project C1 counts, not only a loop's ``sweep.json``. A failed,
  non-200 or malformed answer (any bad element included) scans and sends nothing; a 200 with
  ``[]`` is "no projects", a complete empty snapshot. A listing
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

import argparse
import asyncio
import json
import logging
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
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


#: The time shape of msg-13504 (C1 ``_ISO_Z_RE``): UTC, 1 to 6 fractional digits, ``Z``.
_READ_AT_RE: Final = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z")
#: The route B7 reads its project list from (spirrow-magickit/T-ownership-projects-route).
PROJECTS_PATH: Final = "/v1/ownership/projects"
PROJECTS_SOURCE: Final = "magickit:" + PROJECTS_PATH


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
    # The attempt is counted before the await, so a failed request still appears in M3;
    # bytes only accrue for a returned payload (pinned by
    # tests/test_ownership_push.py::test_listing_failure_is_incomplete and
    # ::test_transport_failure_makes_no_record).
    count = result.requests.setdefault(name, RequestCount())
    count.calls += 1
    payload = await mcp.call_tool(name, arguments)
    count.bytes += len(json.dumps(payload, ensure_ascii=False, default=str).encode("utf-8"))
    return payload


async def scan(
    mcp: ToolCaller,
    projects: Iterable[str],
    load_roster: Callable[[], Mapping[str, Role]],
    *,
    clock: Clock = _now,
    empty_is_authoritative: bool = False,
) -> ScanResult:
    """Judge every open thread of ``projects``.

    An empty ``projects`` makes the scan incomplete (``no_projects``) unless
    ``empty_is_authoritative``: the B7 project route's 200 with ``[]`` means "no projects", so the
    scan is then complete with no records (tests/test_ownership_push.py::
    test_authoritative_empty_project_list_is_a_complete_empty_scan).

    ``scan_started_at`` is taken **before** the roster is loaded, and every ``read_at`` is clamped
    to be no earlier than it, so C1 never refuses the snapshot as ``record_read_before_scan``.
    Transport failures (:class:`MagickitMcpError`, :class:`TimeoutError`) make no record and mark
    the scan incomplete.
    """
    started = clock()
    result = ScanResult(scan_started_at=iso_z(started), projects=sorted(set(projects)))
    if not result.projects:
        if not empty_is_authoritative:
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
        # ``type(total) is int``: bool subclasses int, so ``total: false`` must not pass.
        if len(items) >= LIST_LIMIT or type(total) is not int or len(items) != total:
            result.incomplete.append(f"list_not_whole:{project}:{len(items)}/{total}")
            continue
        seen: set[str] = set()
        for item in items:
            thread_id = item.get("thread_id") if isinstance(item, dict) else None
            if not _is_id(thread_id):
                result.incomplete.append(f"list_row_malformed:{project}")
                continue
            assert isinstance(thread_id, str)
            if thread_id in seen:
                # one record per thread: a repeated row is skipped and the scan is not whole
                result.incomplete.append(f"list_row_duplicate:{project}/{thread_id}")
                continue
            seen.add(thread_id)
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


def encode_body(body: dict[str, Any]) -> bytes:
    """The one byte serialisation used both to send a body and to measure M2."""
    return json.dumps(body, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def http_putter(*, timeout: float = 3.0, transport: Any = None) -> Putter:
    """PUT JSON with httpx, never through a proxy (``trust_env=False``, as in stall_ledger).

    The body bytes are :func:`encode_body`'s, so M2 is the size actually sent (pinned by
    tests/test_ownership_push.py::test_m2_is_the_size_the_putter_sends).
    """
    import httpx

    def put(url: str, body: dict[str, Any]) -> PutResult:
        try:
            with httpx.Client(timeout=timeout, trust_env=False, transport=transport) as client:
                response = client.put(
                    url,
                    content=encode_body(body),
                    headers={"Content-Type": "application/json"},
                )
        except httpx.HTTPError as exc:
            return PutResult(None, type(exc).__name__)
        return PutResult(response.status_code, response.text[:200])

    return put


class RoutingPusher:
    """B5: one single PUT per routed thread, for the projects of the scan list only (msg-13581).

    A project outside ``projects`` makes no record and no PUT: such a record would never be
    re-judged by a snapshot. After the first failed PUT the pusher sends nothing more until
    the end of its life: the loop runner builds one pusher per conductor run, so the failure
    state never outlives the run (msg-13575 Obj-1-5). It never raises, so a failed send cannot
    change routing.
    The judgement goes through :func:`record_from_payload`, i.e. #704's functions.
    """

    def __init__(
        self,
        projects: Iterable[str],
        base_url: str,
        putter: Putter,
        *,
        clock: Clock = _now,
    ) -> None:
        self.projects = frozenset(projects)
        self.base_url = base_url
        self.putter = putter
        self.clock = clock
        self.stopped = False

    def push(
        self,
        project: str,
        thread_id: str,
        latest: Mapping[str, Any],
        roster: Mapping[str, Role],
    ) -> bool:
        """``True`` when a record was sent and accepted (``kept`` included)."""
        if self.stopped or project not in self.projects:
            return False
        try:
            read_at = iso_z(self.clock())
            if is_skipped_thread(thread_id):
                msg_id = latest.get("msg_id")
                if not _is_id(msg_id):
                    return False
                assert isinstance(msg_id, str)
                record: OwnershipRecord | None = OwnershipRecord(
                    project, thread_id, msg_id, State.NONE, read_at
                )
            else:
                envelope = {"thread": {"status": "active"}, "messages": [dict(latest)]}
                record = record_from_payload(project, thread_id, envelope, roster, read_at).record
            if record is None:
                return False
            outcome = self.putter(record_url(self.base_url, record), record.body())
        except Exception as exc:  # routing must not depend on this send
            logger.warning("ownership_push.routing_put_crashed %s: %s", type(exc).__name__, exc)
            self.stopped = True
            return False
        if not outcome.ok:
            logger.warning(
                "ownership_push.routing_put_failed status=%s detail=%s",
                outcome.status,
                outcome.detail,
            )
            self.stopped = True
            return False
        return True


#: Where the dashboard base URL comes from (ADR-2026-09-18-22: env required, fail fast).
DASHBOARD_URL_ENV: Final = "MINDWIRE_DECISION_DASHBOARD_URL"


class ProjectsUnavailableError(Exception):
    """The B7 project list could not be read whole; the pass scans and sends nothing."""


@dataclass(frozen=True)
class GetResult:
    """``status``: the HTTP status (``None``: no response). ``body``: parsed JSON or ``None``."""

    status: int | None
    body: Any = None
    detail: str = ""
    nbytes: int = 0


Getter = Callable[[str], GetResult]


def projects_url(base_url: str) -> str:
    return base_url.rstrip("/") + PROJECTS_PATH


def parse_projects_response(response: GetResult) -> list[str]:
    """The project ids of one ``GET /v1/ownership/projects`` answer.

    Raises :class:`ProjectsUnavailableError` unless the answer is a whole list.

    Only a 200 whose body is ``{"projects": [<id>...], "read_at": <msg-13504 UTC>}`` is a list.
    Every element must be a C1 id (``_ID_RE``) and appear once; one bad element fails the whole
    list, nothing is dropped (msg-15205 advisory 2). ``[]`` is a valid, empty list. Pinned by
    tests/test_ownership_push.py::test_projects_response_rejects_any_bad_element and
    tests/test_ownership_push.py::test_projects_response_failures.
    """
    if response.status != 200:
        raise ProjectsUnavailableError(f"status={response.status} {response.detail}".strip())
    body = response.body
    if not isinstance(body, dict):
        raise ProjectsUnavailableError("body_not_object")
    projects = body.get("projects")
    read_at = body.get("read_at")
    if not isinstance(projects, list):
        raise ProjectsUnavailableError("projects_not_list")
    if not isinstance(read_at, str) or not _READ_AT_RE.fullmatch(read_at):
        raise ProjectsUnavailableError("read_at_malformed")
    try:
        # The shape is right; the calendar and clock values must be too (2027-02-30T25:61:00Z is
        # not a time). Pinned by tests/test_ownership_push.py::test_projects_response_failures.
        datetime.fromisoformat(read_at[:-1] + "+00:00")
    except ValueError:
        raise ProjectsUnavailableError("read_at_malformed") from None
    seen: set[str] = set()
    for item in projects:
        if not _is_id(item):
            raise ProjectsUnavailableError("project_malformed")
        assert isinstance(item, str)
        if item in seen:
            raise ProjectsUnavailableError(f"project_duplicate:{item}")
        seen.add(item)
    return list(projects)


def http_getter(*, timeout: float = 10.0, transport: Any = None) -> Getter:
    """GET JSON with httpx, never through a proxy (``trust_env=False``, as :func:`http_putter`)."""
    import httpx

    def get(url: str) -> GetResult:
        try:
            with httpx.Client(timeout=timeout, trust_env=False, transport=transport) as client:
                response = client.get(url, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            return GetResult(None, None, type(exc).__name__)
        try:
            body = response.json()
        except ValueError:
            return GetResult(response.status_code, None, "body_not_json", len(response.content))
        return GetResult(response.status_code, body, "", len(response.content))

    return get


def fetch_projects(
    base_url: str, getter: Getter, counts: dict[str, RequestCount] | None = None
) -> tuple[list[str], str]:
    """``(projects, PROJECTS_SOURCE)`` from magickit's project route.

    Raises :class:`ProjectsUnavailableError` as :func:`parse_projects_response` does.

    The one GET is counted into ``counts`` under ``ownership_projects`` (M3 covers every input).
    """
    response = getter(projects_url(base_url))
    if counts is not None:
        count = counts.setdefault("ownership_projects", RequestCount())
        count.calls += 1
        count.bytes += response.nbytes
    return parse_projects_response(response), PROJECTS_SOURCE


def load_projects(sweep_config: Path) -> tuple[list[str], str]:
    """B5's project list: ``sweep_projects`` of ``sweep.json`` (msg-13581). B3's full scan reads
    :func:`fetch_projects` instead since B7.

    Returns ``(projects, source)``; ``source`` names the file the list was read from, so the
    dry-run shows the effective list and where it came from.
    """
    from .settled_close.config import sweep_projects

    sweep = json.loads(sweep_config.read_text(encoding="utf-8-sig"))
    if not isinstance(sweep, dict):
        raise ValueError("sweep.json must be an object")
    return sweep_projects(sweep), f"sweep_projects({sweep_config})"


def routing_pusher_from_env(
    sweep_config: Path, env: Mapping[str, str] | None = None
) -> RoutingPusher | None:
    """The B5 pusher a conductor run gets, or ``None`` when B5 is not configured.

    ``None`` when ``MINDWIRE_DECISION_DASHBOARD_URL`` is unset/blank or ``sweep.json`` cannot be
    read: routing must not depend on this send, so a loop run is never refused for it (the CLI is
    where the env is fail-fast). Pinned by
    tests/test_ownership_push.py::test_routing_pusher_from_env_none_without_url_or_sweep.
    """
    url = (os.environ if env is None else env).get(DASHBOARD_URL_ENV, "").strip()
    if not url:
        return None
    try:
        projects, _source = load_projects(sweep_config)
    except (OSError, ValueError) as exc:
        logger.warning("ownership_push.routing_disabled %s: %s", type(exc).__name__, exc)
        return None
    return RoutingPusher(projects, url, http_putter())


def measurement(result: ScanResult, seconds: float) -> dict[str, Any]:
    """M1 (scan seconds), M2 (snapshot body bytes), M3 (input requests by kind)."""
    body = encode_body(result.snapshot_body())
    return {
        "m1_scan_seconds": round(seconds, 3),
        "m2_snapshot_bytes": len(body),
        "m3_requests": {
            name: {"calls": c.calls, "bytes": c.bytes}
            for name, c in sorted(result.requests.items())
        },
    }


def add_arguments(parser: argparse.ArgumentParser) -> None:

    parser.add_argument("--dry-run", action="store_true", help="scan and measure; PUT nothing")
    parser.add_argument("--url", default=None, help="magickit MCP URL (default: in-code/env)")


def run(args: argparse.Namespace) -> int:
    """Print one ASCII JSON line. Exit 0 the pass ran, 2 bad input/config, 1 it crashed.

    An incomplete scan or a refused PUT is not a crash: it is in the JSON line (and the log).
    """
    from .config import load_settings
    from .magickit.client import StreamableHttpChatroomMcp
    from .magickit.read_only import ReadOnlyMcp
    from .pr_ownership import READ_TOOLS

    base_url = os.environ.get(DASHBOARD_URL_ENV, "").strip()
    if not base_url:
        # The dry run needs it too since B7: the project list is read from magickit.
        print(f"ownership-push: {DASHBOARD_URL_ENV} is not set", file=sys.stderr)
        return 2
    try:
        started = time.monotonic()
        project_requests: dict[str, RequestCount] = {}
        try:
            projects, source = fetch_projects(base_url, http_getter(), project_requests)
        except ProjectsUnavailableError as exc:
            # No scan, no snapshot, nothing complete (msg-15200 advisory 4; msg-15205 adv. 2).
            print(
                json.dumps(
                    {
                        "projects": [],
                        "projects_source": PROJECTS_SOURCE,
                        "complete": False,
                        "incomplete": [f"projects_unavailable:{exc}"],
                        "records": 0,
                        "dry_run": bool(args.dry_run),
                        # M3 of the listing GET itself, so a failed dry run still shows it.
                        "m3_requests": {
                            name: {"calls": c.calls, "bytes": c.bytes}
                            for name, c in sorted(project_requests.items())
                        },
                    },
                    ensure_ascii=True,
                    sort_keys=True,
                )
            )
            return 0
        mcp = ReadOnlyMcp(StreamableHttpChatroomMcp(args.url), READ_TOOLS, label="ownership-push")
        result = asyncio.run(
            scan(
                mcp,
                projects,
                lambda: dict(load_settings().conductor.roster),
                empty_is_authoritative=True,
            )
        )
        result.requests.update(project_requests)
        seconds = time.monotonic() - started
        out: dict[str, Any] = {
            "projects": result.projects,
            "projects_source": source,
            "scan_started_at": result.scan_started_at,
            "complete": result.complete,
            "incomplete": result.incomplete,
            "records": len(result.records),
            "dry_run": bool(args.dry_run),
            **measurement(result, seconds),
        }
        if not args.dry_run:
            report = send(result, base_url, http_putter())
            out["send"] = {
                "mode": report.mode,
                "snapshot_status": report.snapshot_status,
                "sent": report.sent,
                "stopped_after_failure": report.stopped_after_failure,
                "detail": report.detail,
            }
    except Exception as exc:
        print(f"ownership-push: pass failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, ensure_ascii=True, sort_keys=True))
    return 0


__all__ = [
    "LIST_LIMIT",
    "OPEN_STATUSES",
    "PROJECTS_PATH",
    "PROJECTS_SOURCE",
    "SNAPSHOT_MAX_RECORDS",
    "GetResult",
    "Judged",
    "OwnershipRecord",
    "ProjectsUnavailableError",
    "PutResult",
    "RoutingPusher",
    "ScanResult",
    "SendReport",
    "State",
    "add_arguments",
    "fetch_projects",
    "http_getter",
    "http_putter",
    "iso_z",
    "load_projects",
    "measurement",
    "parse_projects_response",
    "projects_url",
    "put_records",
    "record_from_payload",
    "record_url",
    "run",
    "scan",
    "send",
    "snapshot_url",
]
