"""M-9h E1..E5: the session side of the job launcher (Windows only).

The implementation moved to :mod:`spirrow_mindwire.adapters.job_session` in M-9i (msg-12505,
thread T-agent-context-redaction-and-post-chokepoint) so the production entry
:mod:`spirrow_mindwire.adapters.job_launcher` and this experiment share one implementation.
This module re-exports it for the M-9h harness and ``tests/test_m9h_job_session.py``.
"""

from __future__ import annotations

from spirrow_mindwire.adapters.job_session import (
    ACCEPTED_TIMEOUT_S,
    CAPTURE,
    CONFIRM_POLL_S,
    CONFIRM_TIMEOUT_S,
    LAUNCHER_WAIT_S,
    RECORD_TIMEOUT_S,
    SESSION_KILL_CODE,
    JobKiller,
    LauncherTrial,
    WinJobOps,
)

__all__ = [
    "ACCEPTED_TIMEOUT_S",
    "CAPTURE",
    "CONFIRM_POLL_S",
    "CONFIRM_TIMEOUT_S",
    "LAUNCHER_WAIT_S",
    "RECORD_TIMEOUT_S",
    "SESSION_KILL_CODE",
    "JobKiller",
    "LauncherTrial",
    "WinJobOps",
]
