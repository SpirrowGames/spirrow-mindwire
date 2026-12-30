"""The daemon's own environment must not select a Python environment for its children.

T-daemon-venv-editable-install-points-at-slot (design r14, Bohr msg-12553; go Einstein msg-12554).
On 2026-12-14 an implementer turn ran ``uv run --active`` in its clone slot with the daemon venv's
``VIRTUAL_ENV`` inherited from the conductor, and uv re-installed the slot's project into the daemon
venv. This module is the detector only. In PR-b1 (#767) NOTHING calls it: no conductor refuses a
venv-selecting environment yet, and the production launch paths do not clear these variables. PR-b2
wires the wrapper-side clear (``deploy/DaemonPython.ps1`` ``Remove-DaemonVenvEnv``) and the
``loop_runner`` refusal that uses this detector; until then the 2026-12-14 failure can recur.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Mapping
from pathlib import Path

# Mirrors $DaemonVenvEnvVars in deploy/DaemonPython.ps1 (tests/test_daemon_env.py pins the two).
DAEMON_VENV_ENV_VARS: tuple[str, ...] = (
    "VIRTUAL_ENV",
    "UV_PROJECT_ENVIRONMENT",
    "PYTHONPATH",
    "PYTHONHOME",
)


def _is_under(path: str, root: Path) -> bool:
    try:
        p = Path(path).resolve()
        r = root.resolve()
    except (OSError, ValueError):
        return False
    return p == r or r in p.parents


def daemon_venv_env_leaks(
    environ: Mapping[str, str] | None = None,
    *,
    venv_root: Path | None = None,
) -> list[str]:
    """Names of what would hand the daemon venv to a child: the variables that are set at all, and
    ``PATH`` when any of its entries lies under ``venv_root``.

    ``venv_root`` defaults to the running interpreter's venv (``sys.prefix`` when it differs from
    ``sys.base_prefix``); outside a venv there is no venv PATH entry to look for.
    """
    env = os.environ if environ is None else environ
    leaks = [name for name in DAEMON_VENV_ENV_VARS if name in env]
    if venv_root is None and sys.prefix != sys.base_prefix:
        venv_root = Path(sys.prefix)
    if venv_root is not None:
        entries = [e for e in env.get("PATH", "").split(os.pathsep) if e]
        if any(_is_under(e, venv_root) for e in entries):
            leaks.append("PATH")
    return leaks
