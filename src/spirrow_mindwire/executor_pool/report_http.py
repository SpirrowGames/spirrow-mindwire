"""The executor's dynamic report over Magickit's HTTP surface (ADR-2026-10-09-23 unit 4c-2;
thread T-adr23-unit4-remote-executors-voxel-dev-and-proof-dev, msg-12450 / 12452 / 12454).

Both ends of one contract live here, so the mapping and its inverse are read side by side:

* :class:`HttpReportPort` — the executor sends its report with
  ``PUT /v1/executor-pool/executors/{name}/report``, in the only shape Magickit accepts
  (spirrow-magickit ``src/magickit/executor_pool/api.py`` at ``1a7684a``: ``awake``,
  ``version``, ``free_slots``, ``clones: {project: {clone_dirty}}``, ``sync_failure``; any other
  key is a 422). Used only when ``[executor_local].magickit_url`` is set; without it the executor
  keeps :class:`~.executor_tick_cli.StdoutReportPort` (INV-0).
* :class:`HttpReportReader` and :func:`observations_from_reports` — the Conductor reads
  ``GET /v1/executor-pool/executors/reports`` and turns each row into the
  :class:`~.select.Observation` the selector already understands.

**One project per remote executor.** Magickit keeps one ``free_slots`` per executor, so a report
can describe the free capacity of one project only. The rule is checked in three places, each
catching a different mistake: the ledger drops a remote row with another number of projects
(:func:`~.ledger.build_ledger`), the HTTP sender refuses a report of another number of projects
(:func:`report_body`), and the reader accepts a row only when its ``clones`` keys are exactly the
ledger's one project (:func:`observation_from_row`).

**Mapping** (msg-12450 §2, msg-12452 §2 and §3):

* ``free_slots`` sent = the executor's free execution slots capped by the project's free clean
  clones; read back as the project's ``free_clean`` when ``clone_dirty`` is false. ``0`` is busy,
  ``clone_dirty`` true is dirty — busy and dirty stay apart (design v2 §4).
* ``sync_failure`` sent = the sync detail whenever the sync failed (``sync failed (no detail)``
  when there is none), never ``None`` then; any non-empty value read back sets
  :attr:`~.select.Observation.sync_failed`, which the selector already excludes.
* freshness: :attr:`~.select.Observation.observed_at` is Magickit's ``reported_at`` — the time
  Magickit received the report, never the time the Conductor read it, so an executor that went
  silent ages out under ``liveness_ttl_s`` (``select.py``'s liveness filter). A row whose
  ``reported_at`` is missing or unreadable is not used.
* ``awake`` false, or a row this module cannot read, gives no observation: the selector then
  treats the executor as offline and ``offline_since`` runs.

``reserved`` is not in Magickit's report and stays ``False`` here (D13 is not wired; a create
refused with ``executor_reserved`` is already re-selected by :mod:`.remote`).

This module posts into no chatroom thread.
"""

from __future__ import annotations

import json
import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx

from ..config import EXECUTOR_HTTP_NAME_PATTERN, executor_name_fits_url, redact_url_userinfo
from .executor_port import TurnRequest, TurnResult
from .executor_report import ExecutorReport
from .ledger import Ledger
from .select import Observation, ProjectClones

logger = logging.getLogger(__name__)

REPORTS_PATH = "/v1/executor-pool/executors"
#: Magickit's one timestamp format (``store.py`` ``format_ts`` at ``1a7684a``).
MAGICKIT_TS_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"
SYNC_FAILED_NO_DETAIL = "sync failed (no detail)"
DEFAULT_TIMEOUT_SECONDS = 10.0


class ReportRefusedError(RuntimeError):
    """The report is not sent: it does not fit Magickit's one-project shape."""


class ReportNotPublishedError(RuntimeError):
    """Magickit did not take the report (transport error, timeout, non-200)."""


# --- executor side -----------------------------------------------------------------------------


DIAGNOSTIC_LIMIT = 300


#: Spellings of ``@`` a server body can carry: literal, JSON-escaped, percent-encoded.
_AT_MARKERS = ("@", "\\u0040", "%40")
WITHHELD_DIAGNOSTIC = "<server-provided text withheld: it may carry URL credentials>"


def response_diagnostic(text: str) -> str:
    """Server-provided ``text`` fit for a log line or an alert, or a fixed placeholder.

    A URL password needs an ``@`` to end the userinfo, but a server can spell that URL in ways
    :func:`redact_url_userinfo` does not recognise (JSON-escaped ``https:\\/\\/``, say). So a
    ``text`` holding any spelling of ``@`` (literal, ``\\u0040`` in any case, ``%40``) is not
    shown at all: :data:`WITHHELD_DIAGNOSTIC` stands in for it. Any other text is cut to
    :data:`DIAGNOSTIC_LIMIT`. Pinned by
    ``tests/test_executor_report_http.py::test_response_diagnostic_withholds_any_at_spelling``
    and ``tests/test_executor_report_http.py::test_response_diagnostic_redacts_before_cutting``.
    """
    lowered = text.lower()
    if any(marker in lowered for marker in _AT_MARKERS):
        return WITHHELD_DIAGNOSTIC
    return redact_url_userinfo(text)[:DIAGNOSTIC_LIMIT]


def report_body(report: ExecutorReport) -> dict[str, Any]:
    """The ``PUT .../report`` body for ``report``, or :class:`ReportRefusedError`.

    Pinned by ``tests/test_executor_report_http.py::test_report_body_maps_one_project`` and
    ``tests/test_executor_report_http.py::test_http_port_refuses_a_report_of_two_projects``.
    """
    if len(report.projects) != 1:
        raise ReportRefusedError(
            f"executor {report.name}: a report sent to Magickit carries exactly one project, "
            f"this one has {len(report.projects)} ({[p.project for p in report.projects]}); "
            "Magickit keeps one free_slots per executor"
        )
    (project,) = report.projects
    clones = project.as_clones()
    sync_failure: str | None = None
    if report.sync_failed:
        sync_failure = report.sync_detail or SYNC_FAILED_NO_DETAIL
    return {
        "awake": True,
        "version": report.version,
        "free_slots": max(0, min(report.free_slots, clones.free_clean)),
        "clones": {project.project: {"clone_dirty": clones.clone_dirty}},
        "sync_failure": sync_failure,
    }


class HttpReportPort:
    """:class:`~.executor_port.ExecutorPort` that sends the report to Magickit.

    Only :meth:`publish_report` talks to Magickit. A version switch is printed as before (its
    ``deploy_history`` adapter is not in 4c-2), and requests are not taken (the executor tick
    still runs ``--report-only``). A failure raises; :class:`~.executor_tick.ExecutorTick`
    catches it, alerts, and the next tick sends the whole report again — the report replaces the
    previous one, so nothing is lost by a missed send. ``client`` may be injected (tests).
    """

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not base_url:
            raise ValueError("HttpReportPort needs Magickit's base URL")
        self._base = base_url.rstrip("/") + REPORTS_PATH
        self._client = client
        self._timeout = timeout

    def publish_report(self, report: ExecutorReport) -> None:
        """Send ``report``; refuse a name that is not one safe URL path segment.

        The name is checked before the URL is built, so ``a/../b``, ``.``/``..`` or a name with
        ``?``/``#`` never reaches the client (which would normalise or split it and publish under
        another executor). Pinned by
        ``tests/test_executor_report_http.py::test_http_port_refuses_a_name_that_changes_the_url``.
        """
        if not executor_name_fits_url(report.name):
            raise ReportRefusedError(
                f"executor {report.name!r}: not sent to Magickit, the name must match "
                f"{EXECUTOR_HTTP_NAME_PATTERN} to be one path segment of the report URL"
            )
        body = report_body(report)
        url = f"{self._base}/{report.name}/report"
        try:
            if self._client is not None:
                response = self._client.put(url, json=body)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    response = client.put(url, json=body)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            # The failure text goes to alerts and stderr: userinfo is redacted from it. Pinned by
            # tests/test_executor_report_http.py::
            #   test_http_port_failure_text_carries_no_url_credentials
            raise ReportNotPublishedError(
                redact_url_userinfo(f"PUT {url}: {type(exc).__name__}: {exc}")
            ) from None
        if response.status_code != 200:
            raise ReportNotPublishedError(
                redact_url_userinfo(f"PUT {url}: {response.status_code}: ")
                + response_diagnostic(response.text)
            )

    def report_switch(self, *, executor: str, from_version: str | None, to_version: str) -> None:
        print(
            json.dumps({"switch": {"executor": executor, "from": from_version, "to": to_version}})
        )

    def next_request(self, executor: str) -> TurnRequest | None:
        return None

    def claim(self, request_id: str, executor: str) -> bool:
        raise RuntimeError("the report port takes no request")

    def reject(self, request_id: str, executor: str, reason: str) -> None:
        raise RuntimeError("the report port takes no request")

    def complete(self, result: TurnResult) -> None:
        raise RuntimeError("the report port takes no request")


# --- Conductor side ----------------------------------------------------------------------------


def parse_reported_at(value: Any) -> float | None:
    """Magickit's ``reported_at`` as epoch seconds, or ``None`` when it is not one."""
    if not isinstance(value, str):
        return None
    try:
        return datetime.strptime(value, MAGICKIT_TS_FORMAT).replace(tzinfo=UTC).timestamp()
    except ValueError:
        return None


@dataclass(frozen=True)
class RowVerdict:
    """One report row as read: the observation, or why there is none."""

    name: str | None
    observation: Observation | None
    problem: str | None = None


def observation_from_row(row: Any, ledger: Ledger) -> RowVerdict:
    """Turn one Magickit report row into an :class:`~.select.Observation` for a remote executor.

    No observation (``problem`` says why) for: a row that is not an object or has no executor
    name; an executor that is not a remote row of the ledger; a missing or unreadable
    ``reported_at``; ``awake`` false; ``free_slots`` not a non-negative int; ``clones`` whose key
    set is not exactly the ledger's one project (mismatch, missing, several, empty), or whose
    ``clone_dirty`` is not a bool; ``sync_failure`` that is neither null nor a string (a failure
    field this module cannot read is not taken as "no failure" — pinned by
    ``tests/test_executor_report_http.py::test_unreadable_sync_failure_gives_no_observation``).
    Pinned by ``tests/test_executor_report_http.py``.
    """
    if not isinstance(row, Mapping):
        return RowVerdict(None, None, f"report row is not an object: {row!r}")
    name = row.get("executor")
    if not isinstance(name, str) or not name:
        return RowVerdict(None, None, f"report row has no executor name: {row!r}")
    executor = ledger.get(name)
    if executor is None or executor.transport != "remote":
        return RowVerdict(name, None, f"report from {name!r}: not a remote executor of the ledger")
    observed_at = parse_reported_at(row.get("reported_at"))
    if observed_at is None:
        return RowVerdict(
            name, None, f"report from {name!r}: reported_at {row.get('reported_at')!r} unreadable"
        )
    if row.get("awake") is not True:
        return RowVerdict(name, None, f"report from {name!r}: not awake")
    free_slots = row.get("free_slots")
    if not isinstance(free_slots, int) or isinstance(free_slots, bool) or free_slots < 0:
        return RowVerdict(name, None, f"report from {name!r}: free_slots {free_slots!r} invalid")
    projects = executor.projects or frozenset()
    clones = row.get("clones")
    if not isinstance(clones, Mapping) or len(projects) != 1 or set(clones) != set(projects):
        have = sorted(clones) if isinstance(clones, Mapping) else clones
        return RowVerdict(
            name,
            None,
            f"report from {name!r}: clones {have!r} are not exactly the ledger's project "
            f"{sorted(projects)}",
        )
    (project,) = projects
    entry = clones[project]
    dirty = entry.get("clone_dirty") if isinstance(entry, Mapping) else None
    if not isinstance(dirty, bool):
        return RowVerdict(name, None, f"report from {name!r}: clone_dirty {dirty!r} not a bool")
    sync_failure = row.get("sync_failure")
    if sync_failure is not None and not isinstance(sync_failure, str):
        return RowVerdict(
            name, None, f"report from {name!r}: sync_failure {sync_failure!r} unreadable"
        )
    if dirty:
        pc = ProjectClones(slots_total=1, leased=0, free_clean=0, free_dirty=1)
    else:
        pc = ProjectClones(slots_total=free_slots, leased=0, free_clean=free_slots, free_dirty=0)
    version = row.get("version")
    return RowVerdict(
        name,
        Observation(
            name=name,
            observed_at=observed_at,
            free_slots=free_slots,
            clones={project: pc},
            version=version if isinstance(version, str) else None,
            sync_failed=isinstance(sync_failure, str) and sync_failure != "",
        ),
    )


def observations_from_reports(rows: Iterable[Any], ledger: Ledger) -> dict[str, Observation]:
    """The remote observations of ``rows``; every row left out is logged at WARNING."""
    out: dict[str, Observation] = {}
    for row in rows:
        verdict = observation_from_row(row, ledger)
        if verdict.observation is None:
            # verdict.problem can quote the server's row: it goes through response_diagnostic.
            # Pinned by tests/test_executor_report_http.py::
            #   test_rejected_row_warning_carries_no_credentials
            logger.warning(
                "executor report not used: %s", response_diagnostic(verdict.problem or "")
            )
            continue
        out[verdict.observation.name] = verdict.observation
    return out


class HttpReportReader:
    """Reads ``GET /v1/executor-pool/executors/reports?max_age_seconds=<n>``.

    ``max_age_seconds`` is ``liveness_ttl_s`` rounded up (Magickit requires it, ``>= 1``); the
    selector still judges each report's age itself. Unreachable Magickit, a non-200 or a body
    that is not ``{"reports": [...]}`` returns no rows and is logged at ERROR — so does a root
    ``httpx`` cannot parse (``InvalidURL``; config load already refuses one, this is the
    backstop). Every remote executor is then offline to the selector, and the local executor
    is unaffected. Pinned by
    ``tests/test_executor_report_http.py::test_reader_failure_gives_no_rows`` and
    ``tests/test_executor_report_http.py::test_reader_with_an_unparsable_root_gives_no_rows``.
    """

    def __init__(
        self,
        base_url: str,
        *,
        client: httpx.Client | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        if not base_url:
            raise ValueError("HttpReportReader needs Magickit's base URL")
        self._url = base_url.rstrip("/") + REPORTS_PATH + "/reports"
        self._client = client
        self._timeout = timeout

    def list_reports(self, max_age_s: float) -> list[Any]:
        params = {"max_age_seconds": max(1, math.ceil(max_age_s))}
        try:
            if self._client is not None:
                response = self._client.get(self._url, params=params)
            else:
                with httpx.Client(timeout=self._timeout) as client:
                    response = client.get(self._url, params=params)
        except (httpx.HTTPError, httpx.InvalidURL) as exc:
            logger.error(
                "executor reports not read: %s: %s",
                type(exc).__name__,
                redact_url_userinfo(str(exc)),
            )
            return []
        if response.status_code != 200:
            logger.error(
                "executor reports not read: %s %s",
                response.status_code,
                response_diagnostic(response.text),
            )
            return []
        try:
            data = response.json()
        except ValueError:
            logger.error("executor reports not read: body is not JSON")
            return []
        rows = data.get("reports") if isinstance(data, Mapping) else None
        if not isinstance(rows, list):
            logger.error(
                "executor reports not read: no 'reports' list in %s",
                response_diagnostic(repr(data)),
            )
            return []
        return rows


__all__ = [
    "MAGICKIT_TS_FORMAT",
    "REPORTS_PATH",
    "SYNC_FAILED_NO_DETAIL",
    "HttpReportPort",
    "HttpReportReader",
    "ReportNotPublishedError",
    "ReportRefusedError",
    "RowVerdict",
    "observation_from_row",
    "observations_from_reports",
    "parse_reported_at",
    "report_body",
]
