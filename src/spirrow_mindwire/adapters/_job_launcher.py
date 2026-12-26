"""M-9i: the wrapper-layer entry that routes the SDK's ``cli_path`` through the job launcher.

Thread T-agent-context-redaction-and-post-chokepoint, design msg-12505 as amended by msg-12507
(N1, F), go msg-12508, relayed by msg-12630. The launcher is owned by the wrapper (adapter)
layer; a role builder only passes a setting. Every role stays ``off`` (msg-12505 §0): nothing
here turns the launcher on, and nothing here removes ``KILL_ON_JOB_CLOSE``.

:func:`resolve_launcher_entry` is the whole decision:

* setting ``None`` / ``"off"`` -> ``None``: the caller builds the options it built before
  (R, pinned by ``tests/test_m9i_job_launcher_entry.py::test_off_returns_none``);
* setting ``"on"`` -> a :class:`LauncherEntry` whose ``cli_path`` is the launcher and whose
  ``env`` carries the real CLI as the target;
* any other value, or ``"on"`` with a missing launcher or a missing target, raises
  :class:`LauncherEntryError`. There is no fallback to the default CLI (F,
  ``tests/test_m9i_job_launcher_entry.py::test_on_never_falls_back``).

A launcher the OS refuses to execute cannot be detected before the spawn; that branch is the
SDK's spawn failure, and the default CLI is not started instead (pinned on Windows by
``tests/test_m9i_job_launcher_entry.py::test_spawn_os_refuses_launcher_does_not_fall_back``,
with its positive control ``test_spawn_positive_control_default_path_starts_the_fake_cli``).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

__all__ = ["LauncherEntry", "LauncherEntryError", "resolve_launcher_entry"]

_VALID = ("off", "on")


class LauncherEntryError(RuntimeError):
    """The launcher was explicitly selected and cannot be used; the session must not start."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True)
class LauncherEntry:
    cli_path: str
    env: dict[str, str]


def resolve_launcher_entry(
    setting: str | None,
    *,
    launcher: str | Path | None,
    target_cli: str | Path | None,
) -> LauncherEntry | None:
    """Resolve the launcher setting for one session (see the module docstring)."""
    if setting is None or setting == "off":
        return None
    if setting not in _VALID:
        raise LauncherEntryError("invalid_setting")
    if launcher is None:
        raise LauncherEntryError("launcher_unset")
    lp = Path(launcher)
    if not lp.is_file():
        raise LauncherEntryError("launcher_missing")
    if target_cli is None or not Path(target_cli).is_file():
        raise LauncherEntryError("target_missing")
    return LauncherEntry(cli_path=str(lp), env={"M9H_TARGET": str(target_cli)})
