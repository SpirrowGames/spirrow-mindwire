"""One executor tick — single-shot, like the Conductor's (ADR-2026-10-09-23 D11; unit 4b).

Order inside one tick:

1. No ``[executor_local]`` → return ``not_configured`` with no git, file or Magickit call (INV-0).
2. Version (D11): compare the version *this process runs* with the newest ``executor/v*`` tag.
   If they differ, sync to the tag and report the switch to ``deploy_history`` (D12). The
   process that synced is still running the old code, so it takes no request this tick; the
   next tick starts on the new code and is the first that may accept. A sync failure, or no
   visible tag, is the executor's own fault: it takes no request, puts the failure in the
   report and says so loudly. It never parks a thread (§2.1 D11).
3. Report (§7 (a)): inspect every slot and replace the whole dynamic report, request or not.
4. Request: only when accepting, the version step neither failed nor switched, the report
   was published, and the report shows a free execution slot (``free_slots > 0``; phase 1 runs
   one turn at a time, so any lease makes the executor ``busy`` and it does not even look at
   the queue — pinned by
   ``tests/test_executor_tick.py::test_busy_executor_does_not_claim_a_matching_request``).
   A request whose tag is not this process's running version, or whose project
   this executor does not serve, is rejected *before* it is claimed (a pre-claim failure, D5).
   Otherwise it is claimed; a lost claim (withdrawn or taken) does nothing. A claimed request
   is run and its result returned with the claim token. A claim without a usable token starts
   nothing and sends nothing; a runner that raises sends no complete, and a refused complete is
   not re-sent (4c-3, Obj-33-3 / Obj-29-1; pinned by
   ``tests/test_executor_tick.py::test_unusable_claim_token_starts_nothing``,
   ``::test_runner_that_raises_sends_no_complete`` and ``::test_refused_complete_is_sent_once``).

Every step is injected, so the tests run it against fakes (``tests/test_executor_tick.py``).
"""

from __future__ import annotations

import logging
import threading
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal, Protocol

from ..config import ExecutorLocalConfig
from .executor_port import ExecutorPort, TurnRequest, TurnResult, usable_claim_token
from .executor_report import ExecutorReport, SlotCheck, build_report

logger = logging.getLogger(__name__)

TickStatus = Literal[
    "not_configured",
    "switched",
    "sync_failed",
    "report_failed",
    "idle",
    "busy",
    "rejected",
    "claim_lost",
    "claim_token_invalid",
    "run_failed",
    "complete_refused",
    "ran",
]


class VersionSyncError(Exception):
    """Fetching tags or moving the executor's code checkout to a tag failed."""


class VersionSync(Protocol):
    def running_version(self) -> str | None:
        """The ``executor/v*`` tag of the code this process was started from (``None``: none)."""

    def latest_tag(self) -> str | None:
        """The newest ``executor/v*`` tag visible after fetching.

        Raises :class:`VersionSyncError`.
        """

    def sync_to(self, tag: str) -> None:
        """Move the executor's code checkout to ``tag``. Raises :class:`VersionSyncError`."""


class TurnRunner(Protocol):
    def run(self, request: TurnRequest, report: ExecutorReport) -> TurnResult:
        """Run one claimed turn in a slot of ``request.project``.

        ``report`` is this tick's report: its clean slots are the runner's *candidates* only, never
        a write permission (Bohr msg-10927 §2 steps 1 and 4).
        """


@dataclass(frozen=True)
class TickOutcome:
    status: TickStatus
    report: ExecutorReport | None = None
    request_id: str | None = None
    alerts: tuple[str, ...] = ()
    detail: str | None = None


def version_mismatch_reason(running: str | None, requested: str) -> str:
    """The rejection text D11 fixes: ``実行機バージョン不一致: 手元 X / 依頼 Y``."""
    return f"実行機バージョン不一致: 手元 {running or '(none)'} / 依頼 {requested}"


#: Seconds between heartbeats while a claimed turn runs (sent from this process, condition 10).
HEARTBEAT_INTERVAL_S = 60.0


class _Heartbeat:
    """Sends ``port.heartbeat`` every ``interval`` seconds from a daemon thread of the tick
    process that holds the claim token, until :meth:`stop`. A refused heartbeat (``False``)
    ends the beating and is not re-sent; a raising one is logged without its text and the next
    beat is tried. Pinned by ``tests/test_executor_tick.py::test_heartbeat_runs_during_the_turn``
    and ``tests/test_executor_tick.py::test_refused_heartbeat_is_not_resent``; the raising case by
    ``tests/test_executor_tick.py::test_raising_heartbeat_is_logged_without_text_and_retried``."""

    def __init__(
        self, port: ExecutorPort, request_id: str, executor: str, token: str, interval: float
    ) -> None:
        self._port = port
        self._request_id = request_id
        self._executor = executor
        self._token = token
        self._interval = interval
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="executor-heartbeat", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._thread.join()

    def _loop(self) -> None:
        while not self._stop.wait(self._interval):
            try:
                ok = self._port.heartbeat(self._request_id, self._executor, self._token)
            except Exception as exc:
                logger.error("heartbeat %s failed: %s", self._request_id, type(exc).__name__)
                continue
            if not ok:
                logger.error("heartbeat %s refused; no further heartbeat", self._request_id)
                return


@dataclass
class ExecutorTick:
    config: ExecutorLocalConfig | None
    slots_root: Path | None
    slots_per_repo: int
    port: ExecutorPort
    sync: VersionSync
    runner: TurnRunner
    check: SlotCheck
    leased: Callable[[], Mapping[str, Collection[str]]]
    clock: Callable[[], float]
    accept_requests: bool = True
    heartbeat_interval_s: float = HEARTBEAT_INTERVAL_S
    _alerts: list[str] = field(default_factory=list)

    def run(self) -> TickOutcome:
        cfg = self.config
        if cfg is None:
            return TickOutcome("not_configured")
        if self.slots_root is None:  # MindwireSettings refuses this; guard the direct caller.
            raise ValueError("[executor_local] needs loop.slots_root")
        self._alerts = []

        running = self.sync.running_version()
        switched, sync_detail = self._follow_tag(cfg.name, running)
        sync_failed = sync_detail is not None

        report = build_report(
            name=cfg.name,
            now=self.clock(),
            version=running,
            slots_root=self.slots_root,
            projects=cfg.projects,
            slots_per_repo=self.slots_per_repo,
            leased=self.leased(),
            check=self.check,
            sync_failed=sync_failed,
            sync_detail=sync_detail,
        )
        try:
            self.port.publish_report(report)
        except Exception as exc:
            self._alert(f"executor {cfg.name}: dynamic report not published: {exc}")
            return self._out("report_failed", report, detail=str(exc))

        if sync_failed:
            return self._out("sync_failed", report, detail=sync_detail)
        if switched:
            return self._out("switched", report)
        if not self.accept_requests:
            return self._out("idle", report)
        if report.free_slots <= 0:
            return self._out("busy", report)
        return self._take_request(cfg, running, report)

    # -- version (D11 / D12) -------------------------------------------------------------------

    def _follow_tag(self, name: str, running: str | None) -> tuple[bool, str | None]:
        """``(switched, failure_detail)``. A failure is reported and alerted, never raised."""
        try:
            latest = self.sync.latest_tag()
        except VersionSyncError as exc:
            return False, self._sync_fail(name, f"tag fetch failed: {exc}")
        if latest is None:
            return False, self._sync_fail(name, "no executor/v* tag is visible")
        if latest == running:
            return False, None
        try:
            self.sync.sync_to(latest)
        except VersionSyncError as exc:
            return False, self._sync_fail(name, f"sync to {latest} failed: {exc}")
        try:
            self.port.report_switch(executor=name, from_version=running, to_version=latest)
        except Exception as exc:
            self._alert(f"executor {name}: switched to {latest} but deploy_history failed: {exc}")
        return True, None

    def _sync_fail(self, name: str, detail: str) -> str:
        self._alert(f"executor {name}: version sync failed, taking no request: {detail}")
        return detail

    # -- request ---------------------------------------------------------------------------------

    def _take_request(
        self, cfg: ExecutorLocalConfig, running: str | None, report: ExecutorReport
    ) -> TickOutcome:
        req = self.port.next_request(cfg.name)
        if req is None:
            return self._out("idle", report)
        if req.tag != running:
            reason = version_mismatch_reason(running, req.tag)
            self.port.reject(req.request_id, cfg.name, reason)
            return self._out("rejected", report, request_id=req.request_id, detail=reason)
        if req.project not in cfg.projects:
            reason = f"project {req.project!r} is not served by executor {cfg.name}"
            self.port.reject(req.request_id, cfg.name, reason)
            return self._out("rejected", report, request_id=req.request_id, detail=reason)
        grant = self.port.claim(req.request_id, cfg.name)
        if grant is None:
            return self._out("claim_lost", report, request_id=req.request_id)
        token = usable_claim_token(grant)
        if token is None:
            # Obj-33-3: without a usable token no legitimate complete can follow, so the turn is
            # not started and nothing is sent; the row stays claimed for the Conductor (10).
            self._alert(f"executor {cfg.name}: claim {req.request_id} carried no usable token")
            return self._out("claim_token_invalid", report, request_id=req.request_id)
        beat = _Heartbeat(self.port, req.request_id, cfg.name, token, self.heartbeat_interval_s)
        beat.start()
        try:
            try:
                result = self.runner.run(req, report)
            finally:
                # Obj-r1-4: also on BaseException. Pinned by tests/test_executor_tick.py::
                # test_heartbeat_stops_when_runner_raises_base_exception.
                beat.stop()
        except Exception:
            # Obj-29-1: a run that raised, at whatever stage, writes no complete; the row stays
            # and only an individual investigation clears it. The exception text is not logged
            # into the alert (it could carry server strings).
            logger.exception("executor turn %s raised", req.request_id)
            self._alert(f"executor {cfg.name}: turn {req.request_id} raised; no complete sent")
            return self._out("run_failed", report, request_id=req.request_id)
        if not self.port.complete(result, token, executor=cfg.name):
            self._alert(f"executor {cfg.name}: complete {req.request_id} refused; not re-sent")
            return self._out("complete_refused", report, request_id=req.request_id)
        return self._out("ran", report, request_id=req.request_id)

    # -- helpers ---------------------------------------------------------------------------------

    def _alert(self, msg: str) -> None:
        logger.error(msg)
        self._alerts.append(msg)

    def _out(
        self,
        status: TickStatus,
        report: ExecutorReport,
        *,
        request_id: str | None = None,
        detail: str | None = None,
    ) -> TickOutcome:
        return TickOutcome(
            status, report=report, request_id=request_id, alerts=tuple(self._alerts), detail=detail
        )
