"""``mindwire executor-tick`` — one single-shot executor tick (ADR-2026-10-09-23 D11; unit 4b).

* No ``[executor_local]`` in the config: prints ``{"status": "not_configured"}`` and exits 0
  having run no git command and written nothing (INV-0). Pinned by
  ``tests/test_executor_tick_cli.py::test_unconfigured_host_is_a_no_op``.
* ``--report-only``: follows the tag, inspects every slot and publishes the full dynamic report;
  requests are never taken. This is the mode the first real-machine step of design v1 §5 runs
  in. Where the report goes is chosen from the config before anything is checked (msg-12454):
  without ``[executor_local].magickit_url`` it is printed as one JSON line on stdout exactly as
  in unit 4b, whatever the number of projects (INV-0, pinned by
  ``tests/test_executor_tick_cli.py::test_report_only_prints_two_projects_without_a_magickit_url``);
  with it, it is sent to Magickit by :class:`~.report_http.HttpReportPort`, which refuses a
  report of other than one project (pinned by
  ``tests/test_executor_tick_cli.py::test_magickit_url_with_two_projects_sends_nothing``).
* Without ``--report-only`` it refuses with exit 2: unit 4b has no adapter to Magickit's request
  API (Bohr msg-10898 §2 — the API is not confirmed against Magickit ``main``, and its
  idempotency contract is a pending dependency). Pinned by
  ``tests/test_executor_tick_cli.py::test_request_mode_is_refused_without_a_magickit_adapter``.

Exit 0 whenever the tick reached a verdict, including a sync failure (which is printed and
alerted on stderr): one unreachable GitHub must not look like a crashed tick.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

from ..clone_guard import CloneGuard, DirtyCloneError
from ..clone_slot_lease import LeaseStore
from ..config import load_settings
from .executor_port import ClaimGrant, TurnRequest, TurnResult
from .executor_report import ExecutorReport
from .executor_tick import ExecutorTick
from .git_version_sync import GitVersionSync
from .report_http import HttpReportPort

EXIT_REFUSED = 2


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", type=Path, default=None, help="mindwire.toml (default location)")
    p.add_argument("--state-dir", type=Path, required=True, help="the loop state dir (slot leases)")
    p.add_argument(
        "--code-dir",
        type=Path,
        default=None,
        help="the executor's own mindwire checkout (default: the one this process runs from)",
    )
    p.add_argument(
        "--report-only",
        action="store_true",
        help=(
            "publish the dynamic report (to Magickit when [executor_local].magickit_url is set, "
            "else on stdout); take no request"
        ),
    )


class StdoutReportPort:
    """Report-only port: the report and a version switch go to stdout; there are no requests."""

    def publish_report(self, report: ExecutorReport) -> None:
        print(json.dumps({"report": report.to_json()}, ensure_ascii=False))

    def report_switch(self, *, executor: str, from_version: str | None, to_version: str) -> None:
        print(
            json.dumps({"switch": {"executor": executor, "from": from_version, "to": to_version}})
        )

    def next_request(self, executor: str) -> TurnRequest | None:
        return None

    def claim(self, request_id: str, executor: str) -> ClaimGrant | None:
        raise RuntimeError("report-only port takes no request")

    def reject(self, request_id: str, executor: str, reason: str) -> None:
        raise RuntimeError("report-only port takes no request")

    def heartbeat(self, request_id: str, executor: str, claim_token: str) -> bool:
        raise RuntimeError("report-only port takes no request")

    def complete(self, result: TurnResult, claim_token: str, *, executor: str) -> bool:
        raise RuntimeError("report-only port takes no request")


class _NoRunner:
    def run(self, request: TurnRequest, report: ExecutorReport) -> TurnResult:
        raise RuntimeError("report-only tick runs no turn")


def slot_check(path: Path) -> str | None:
    """The clone guard's own check, in slot mode (a slot sits on a thread branch by design)."""
    try:
        CloneGuard(path, slot_mode=True).check()
    except DirtyCloneError as exc:
        return exc.reason.value
    return None


def _default_code_dir() -> Path:
    return Path(__file__).resolve().parents[3]


def _report_port(magickit_url: str | None) -> StdoutReportPort | HttpReportPort:
    """The port is chosen from the config first; only the HTTP one checks the project count."""
    if magickit_url is None:
        return StdoutReportPort()
    return HttpReportPort(magickit_url)


def run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    cfg = settings.executor_local
    if cfg is None:
        print(json.dumps({"status": "not_configured"}))
        return 0
    if not args.report_only:
        print(
            "executor-tick: request handling needs the Magickit request adapter, which this "
            "build does not have (ADR-2026-10-09-23 unit 4c dependency); use --report-only",
            file=sys.stderr,
        )
        return EXIT_REFUSED
    store = LeaseStore(args.state_dir)
    tick = ExecutorTick(
        config=cfg,
        slots_root=settings.loop.slots_root,
        slots_per_repo=settings.loop.resolved_slots_per_repo(),
        port=_report_port(cfg.magickit_url),
        sync=GitVersionSync(args.code_dir or _default_code_dir()),
        runner=_NoRunner(),
        check=slot_check,
        leased=lambda: {
            repo: {lease.slot for lease in store.leases(repo)} for repo in cfg.projects.values()
        },
        clock=time.time,
        accept_requests=False,
    )
    out = tick.run()
    for alert in out.alerts:
        print(f"executor-tick: ALERT {alert}", file=sys.stderr)
    print(json.dumps({"status": out.status, "detail": out.detail}, ensure_ascii=False))
    return 0
