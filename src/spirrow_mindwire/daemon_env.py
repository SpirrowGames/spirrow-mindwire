"""Refuse a conductor that still carries the daemon venv's environment.

Thread: T-daemon-venv-editable-install-points-at-slot (design r14, Bohr msg-12553; go: Einstein
msg-12554). On 2026-12-14 an implementer turn inherited ``VIRTUAL_ENV`` from the conductor (started
by ``uv run``) and its ``uv run --active`` re-installed the slot's project into the daemon venv.
The wrappers now drop that environment before starting the daemon's Python
(``deploy/DaemonPython.ps1`` ``Remove-DaemonVenvEnv``); this is the Python-side check that they did,
so every agent turn the conductor spawns starts without a way back into the daemon venv.

Pinned by ``tests/test_daemon_env.py``.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import PureWindowsPath

#: Variables that select or extend a Python environment. Present at all (even empty) = refused.
VENV_SELECTING_VARS: tuple[str, ...] = (
    "VIRTUAL_ENV",
    "UV_PROJECT_ENVIRONMENT",
    "PYTHONPATH",
    "PYTHONHOME",
)


def _norm(path: str) -> str:
    # Case-insensitive, separator-normalised, no trailing separator (the deploy host is Windows;
    # on POSIX the lower-casing only makes the check stricter).
    return str(PureWindowsPath(path.replace("/", "\\"))).rstrip("\\").lower()


def _under(path: str, root: str) -> bool:
    p, r = _norm(path), _norm(root)
    return bool(p) and (p == r or p.startswith(r + "\\"))


def inherited_venv_env_problems(environ: Mapping[str, str], venv_root: str) -> list[str]:
    """Return one line per inherited venv setting; an empty list means the environment is clean.

    ``venv_root`` is the daemon venv (``sys.prefix`` of the running interpreter). A PATH entry
    under it is refused as well as the variables in :data:`VENV_SELECTING_VARS`.
    """
    problems = [f"{name} is set" for name in VENV_SELECTING_VARS if name in environ]
    path_value = environ.get("PATH", environ.get("Path", ""))
    for entry in path_value.split(os.pathsep):
        if entry and _under(entry, venv_root):
            problems.append(f"PATH has an entry under the daemon venv: {entry}")
    return problems
