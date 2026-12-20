"""M-9i: the opt-in job-launcher entry of the SDK wrapper (Windows only; off by default).

Thread T-agent-context-redaction-and-post-chokepoint: Bohr msg-12505 (scope: the wrapper entry and
its verification only; no role enabled, no deployment, no lifting of KILL_ON_JOB_CLOSE),
msg-12507 (N1 and F revised), Einstein's go msg-12508, ruling msg-12630.

This module is the part of the entry that runs BEFORE anything is started: it reads the opt-in
setting and turns it into the ``cli_path`` / ``env`` the SDK is given. The launcher itself is the
M-9h C# program (``scripts/m9h_launcher.cs``); this module never builds, fetches or pins it: in
M-9i the launcher is a test-managed build artefact whose path the caller hands in (msg-12505 §2
"生成物").

Refusal rule (msg-12505 F, msg-12508 DECIDED [security-tighten]): when the setting is ``on``, every
failure here raises :class:`JobLauncherRefusedError` and no ``cli_path`` is produced, so the caller
has nothing to start; there is no return value that means "use the default CLI instead". ``off``
returns ``None`` and the caller's options are left exactly as they were. Each refusal stage is
pinned by ``tests/test_job_launcher_entry.py``.
"""

from __future__ import annotations

import secrets
import sys
import tempfile
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

MODE_OFF = "off"
MODE_ON = "on"
MODES = (MODE_OFF, MODE_ON)

#: Refusal stages before any process is started (numbers are what a measurement emits).
PRE_LAUNCH_STAGES = {
    "invalid_setting": 1,
    "not_windows": 2,
    "launcher_missing": 3,
    "target_not_absolute": 4,
    "target_missing": 5,
}

#: The launcher reads its failure-injection switches from these environment names
#: (``scripts/m9h_launcher.cs`` header). They exist for the M-9h experiments only, so the entry
#: removes them from whatever environment it is given (msg-12427 Obj-35-1).
_TEST_ONLY_ENV_PREFIXES = ("M9H_TEST_", "M9H_SELFTEST")
_LAUNCHER_ENV_KEYS = ("M9H_DIR", "M9H_NONCE", "M9H_TARGET", "M9H_ACK_TIMEOUT_MS", "M9H_TARGET_ARGS")

DEFAULT_ACK_TIMEOUT_MS = 10000


class JobLauncherRefusedError(Exception):
    """The launcher entry refused to start anything; ``stage`` names where (no fallback)."""

    def __init__(self, stage: str) -> None:
        super().__init__(f"job launcher refused: {stage}")
        self.stage = stage


@dataclass(frozen=True)
class JobLauncherSetting:
    """The opt-in setting a role builder passes through (msg-12505 §0: the builder passes the
    setting only; starting, holding and reclaiming belong to the wrapper)."""

    mode: str = MODE_OFF
    launcher_path: Path | None = None

    @classmethod
    def parse(cls, mode: object, launcher_path: object = None) -> JobLauncherSetting:
        """Exactly ``"off"`` or ``"on"``; anything else (case variants, booleans, empty) refuses.

        ``on`` also needs ``launcher_path``. A value that is not one of the two is refused rather
        than read as either, because reading it as ``off`` would silently run unprotected and
        reading it as ``on`` would guess at what the operator meant (msg-12506 Obj-36-8).
        """
        if not isinstance(mode, str) or mode not in MODES:
            raise JobLauncherRefusedError("invalid_setting")
        if mode == MODE_OFF:
            return cls()
        if not isinstance(launcher_path, (str, Path)) or not str(launcher_path):
            raise JobLauncherRefusedError("invalid_setting")
        return cls(mode=MODE_ON, launcher_path=Path(launcher_path))

    @property
    def enabled(self) -> bool:
        return self.mode == MODE_ON


@dataclass(frozen=True)
class LaunchPlan:
    """What the SDK is given when the setting is on: the launcher as ``cli_path`` and the launcher's
    configuration in ``env``. One fresh directory and nonce per plan (msg-12283 Obj-30-2)."""

    cli_path: str
    trial_dir: Path
    nonce: str
    target: str
    ack_timeout_ms: int = DEFAULT_ACK_TIMEOUT_MS

    def launcher_env(self) -> dict[str, str]:
        return {
            "M9H_DIR": str(self.trial_dir),
            "M9H_NONCE": self.nonce,
            "M9H_TARGET": self.target,
            "M9H_ACK_TIMEOUT_MS": str(self.ack_timeout_ms),
        }

    def merge_env(self, base: Mapping[str, str]) -> dict[str, str]:
        """``base`` without any test-only or stale launcher entries, plus this plan's entries."""
        out = {
            k: v
            for k, v in base.items()
            if not k.startswith(_TEST_ONLY_ENV_PREFIXES) and k not in _LAUNCHER_ENV_KEYS
        }
        out.update(self.launcher_env())
        return out


def plan_launch(
    setting: JobLauncherSetting,
    *,
    target_cli: str | Path,
    trial_root: Path,
    platform: str = sys.platform,
    ack_timeout_ms: int = DEFAULT_ACK_TIMEOUT_MS,
) -> LaunchPlan | None:
    """``None`` when off; a :class:`LaunchPlan` when on and every pre-launch check holds.

    ``target_cli`` is the CLI the launcher starts inside the job. It has to be an absolute path to
    an existing file: a bare name would be resolved by the launcher's own search, which is not
    the search the SDK would have done, so the entry would no longer know what it started.
    """
    if not setting.enabled:
        return None
    if platform != "win32":
        raise JobLauncherRefusedError("not_windows")
    launcher = setting.launcher_path
    if launcher is None or not launcher.is_file():
        raise JobLauncherRefusedError("launcher_missing")
    target = Path(target_cli)
    if not target.is_absolute():
        raise JobLauncherRefusedError("target_not_absolute")
    if not target.is_file():
        raise JobLauncherRefusedError("target_missing")
    trial_root.mkdir(parents=True, exist_ok=True)
    trial_dir = Path(tempfile.mkdtemp(prefix="m9i-", dir=trial_root))
    return LaunchPlan(
        cli_path=str(launcher),
        trial_dir=trial_dir,
        nonce=secrets.token_hex(16),
        target=str(target),
        ack_timeout_ms=ack_timeout_ms,
    )
