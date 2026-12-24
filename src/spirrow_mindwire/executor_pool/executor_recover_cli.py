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

This build runs no recovery step yet: removing remote rows whose ``completed_with_claim_token``
is true needs the Magickit read wired in the follow-up commit on this branch, so until then any
remaining row keeps the exit at ``10``, which stops launches (the fail-safe direction).
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from ..config import load_settings
from .recover_verdict import stop_verdict


def add_arguments(p: argparse.ArgumentParser) -> None:
    p.add_argument("--config", type=Path, default=None, help="mindwire.toml (default location)")
    p.add_argument("--state-dir", type=Path, required=True, help="the conductor's state dir")


def run(args: argparse.Namespace) -> int:
    settings = load_settings(args.config)
    if not settings.executor_pool.executor_recover:
        print(json.dumps({"status": "not_configured"}))
        return 0
    verdict = stop_verdict(args.state_dir)
    if verdict.line is not None:
        print(verdict.line)
    return verdict.exit_code
