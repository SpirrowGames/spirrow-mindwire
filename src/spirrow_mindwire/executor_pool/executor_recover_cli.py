"""``mindwire executor-recover`` — the sweep's pre-launch stop check (ADR-2026-10-09-23 4c-3b).

Thread msg-12681 §3a: when ``[executor_pool].executor_recover`` is on, the sweep runs this before
any launch and launches nothing on a non-zero exit (``deploy/lib/ExecutorRecoverGate.ps1``).

* ``executor_recover`` off (the default): prints ``{"status": "not_configured"}``, exits 0 and
  reads no state file (INV-0). Pinned by
  ``tests/test_executor_recover_cli.py::test_off_is_a_no_op_that_reads_no_state``.
* On: prints the ``stop-reason=`` line of :func:`.recover_verdict.stop_verdict` and exits ``10``,
  or exits 0 printing nothing. Pinned by
  ``tests/test_executor_recover_cli.py::test_on_with_no_inflight_file_stops_marker_absent`` and
  ``tests/test_executor_recover_cli.py::test_on_with_empty_ledgers_exits_zero``.

Before the verdict, when ``[executor_pool].magickit_url`` is set, it runs the recovery step
:func:`.recover_rows.recover_completed` against Magickit, which clears a remote run only when its
request completed with the claim token. Without ``magickit_url`` no recovery runs and any remaining
row keeps the exit at ``10`` (the fail-safe direction). Pinned by
``tests/test_executor_recover_cli.py::test_on_recovers_a_completed_remote_run_then_exits_zero`` and
``tests/test_executor_recover_cli.py::test_on_without_magickit_url_runs_no_recovery``.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from ..config import load_settings
from .recover_rows import recover_completed
from .recover_verdict import stop_verdict
from .remote import TurnRequestClient
from .remote_magickit import HttpTurnRequestClient


def _client_for(magickit_url: str) -> TurnRequestClient:
    return HttpTurnRequestClient(magickit_url)


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", type=Path, default=None, help="mindwire.toml (default location)")
    p.add_argument("--state-dir", type=Path, required=True, help="the conductor's state dir")


def run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    if not settings.executor_pool.executor_recover:
        print(json.dumps({"status": "not_configured"}))
        return 0
    url = settings.executor_pool.magickit_url
    if url is not None:
        asyncio.run(recover_completed(args.state_dir, _client_for(url)))
    verdict = stop_verdict(args.state_dir)
    if verdict.line is not None:
        print(verdict.line)
    return verdict.exit_code
