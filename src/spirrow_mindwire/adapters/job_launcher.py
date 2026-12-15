"""M-9i: the production entry that starts a role's CLI through the job launcher (opt-in, Windows).

Thread ``T-agent-context-redaction-and-post-chokepoint``: design msg-12505 as amended by
msg-12507 (N1 / F), and Einstein's go that followed msg-12507. This module is the wrapper
(adapter) layer of that design: a role builder only hands it a setting
(:func:`parse_launcher_setting`); starting the launcher, holding the session's references,
reclaiming on failure and on cancellation all live here.

Scope (msg-12505 §0): nothing in this module is turned on by any role. The setting defaults to
``off`` and, off, :func:`launch_entry` returns the caller's options unchanged and no transport,
so the SDK starts its CLI exactly as before (pinned by
``tests/test_job_launcher.py::test_off_returns_the_options_unchanged``). No code here or in
:mod:`.job_session` calls ``SetInformationJobObject``, so ``KILL_ON_JOB_CLOSE`` set by the
launcher is never lifted
(``tests/test_job_launcher.py::test_nothing_lifts_kill_on_job_close``). The launcher binary
is built by the tests: no production placement and no hash pin (the next round, msg-12505 §4).

On (an absolute path to the launcher ``.exe``), :class:`LauncherTransport` starts the SDK's
process as the launcher and refuses — never falls back to the default CLI — at every stage
(msg-12505 §2 F, msg-12507 F). Each refusal raises :class:`LauncherStartRefusedError` with:

- ``stage``: ``invalid_setting`` is raised by :func:`parse_launcher_setting` as
  :class:`LauncherSettingError` instead; then ``not_windows``, ``launcher_missing`` and
  ``launcher_not_started`` (nothing was started, so there is nothing to reclaim), or
  ``capture:<reason>`` with a :data:`spirrow_mindwire.adapters.job_session.CAPTURE` reason
  (the launcher was started and the M-9h E0 / E2 / E5 refusal order ran);
- ``reclaim``: ``nothing_started``; ``launcher_stopped`` (the launcher was terminated and its
  exit seen; the job then closes under ``KILL_ON_JOB_CLOSE``); ``launcher_stop_failed`` /
  ``launcher_wait_timeout`` (reclaiming could not be confirmed — reported as a failure, never
  as reclaimed).

Pins: ``tests/test_job_launcher.py`` (setting parse, each F stage, no default-CLI spawn, the
cancel wrapper's order and the off path).

Records hold stage / reclaim words, pids, handle values, the nonce and times only (C-42).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import shutil
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any, cast

import anyio
from claude_agent_sdk import HookMatcher
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport
from claude_agent_sdk.types import HookCallback as SdkHookCallback

from spirrow_mindwire.adapters.job_session import JobKiller, LauncherTrial

if TYPE_CHECKING:
    # Annotation only: this module never builds options. It replaces fields on the options a
    # role adapter built (and isolated); see ``_NOT_SDK_BACKED`` in tests/test_session_isolation.py.
    import claude_agent_sdk

__all__ = [
    "LAUNCHER_OFF",
    "LaunchEntry",
    "LauncherSetting",
    "LauncherSettingError",
    "LauncherStartRefusedError",
    "LauncherTransport",
    "hooks_intervening_on_cancel",
    "launch_entry",
    "parse_launcher_setting",
]

#: The only spelling of "off" besides ``None`` (the default).
LAUNCHER_OFF = "off"
#: How long to wait for the launcher's exit after terminating it on a refusal (seconds).
LAUNCHER_STOP_WAIT_S = 5.0
#: Launcher variables a production start always sets empty, so a value inherited from the host
#: environment (the SDK merges ``os.environ`` under ``options.env``) can never inject an M-9h
#: test failure or self-test into a production start.
_NEUTRALISED = ("M9H_TEST_FAIL", "M9H_TEST_FAIL_TERMINATE", "M9H_SELFTEST", "M9H_TARGET_ARGS")

_ABORT_TO_RECLAIM = {
    "ok": "launcher_stopped",
    "terminate_failed": "launcher_stop_failed",
    "wait_timeout": "launcher_wait_timeout",
}

HookCallback = Callable[[Any, "str | None", Any], Awaitable[dict[str, Any]]]


class LauncherSettingError(ValueError):
    """The opt-in setting is neither off nor an absolute ``.exe`` path (the value is not echoed)."""


class LauncherStartRefusedError(RuntimeError):
    """The launcher route was selected and did not start a verified session; no fallback ran."""

    def __init__(self, stage: str, reclaim: str) -> None:
        super().__init__(f"job launcher refused: stage={stage} reclaim={reclaim}")
        self.stage = stage
        self.reclaim = reclaim


@dataclass(frozen=True)
class LauncherSetting:
    """``launcher is None`` means off."""

    launcher: Path | None = None

    @property
    def enabled(self) -> bool:
        return self.launcher is not None


def parse_launcher_setting(value: object) -> LauncherSetting:
    """``None`` or ``"off"`` → off; an absolute path ending in ``.exe`` → on; anything else is
    refused with :class:`LauncherSettingError` (msg-12505 F: an invalid setting refuses)."""
    if value is None or value == LAUNCHER_OFF:
        return LauncherSetting()
    if isinstance(value, Path):
        value = str(value)
    if not isinstance(value, str) or not value or value != value.strip():
        raise LauncherSettingError("job launcher setting must be 'off' or an absolute .exe path")
    win = PureWindowsPath(value)
    if not win.is_absolute() or win.suffix.lower() != ".exe":
        raise LauncherSettingError("job launcher setting must be 'off' or an absolute .exe path")
    return LauncherSetting(Path(value))


def _intervening(callback: HookCallback, killer: JobKiller) -> HookCallback:
    """On a cancellation of ``callback``: terminate the job and confirm (shielded), then re-raise.

    The callback reaps its own children before it re-raises (the redaction shim does, in its
    shielded ``finally``), so the order is shim reap → request → confirm → re-raise, as M-9h E3.
    The cancellation is re-raised whatever the intervention's outcome (P5 condition 3).
    """
    cancelled = anyio.get_cancelled_exc_class

    async def wrapped(data: Any, tid: str | None, ctx: Any) -> dict[str, Any]:
        try:
            return await callback(data, tid, ctx)
        except BaseException as exc:
            if isinstance(exc, (asyncio.CancelledError, cancelled())):
                with anyio.CancelScope(shield=True):
                    await killer.intervene()
            raise

    return wrapped


def hooks_intervening_on_cancel(
    hooks: Mapping[Any, list[HookMatcher]] | None, killer: JobKiller
) -> dict[Any, list[HookMatcher]]:
    """Every callback of every matcher wrapped by :func:`_intervening`; matchers kept as given."""
    return {
        event: [
            dataclasses.replace(
                m,
                hooks=[
                    cast(SdkHookCallback, _intervening(cast(HookCallback, cb), killer))
                    for cb in m.hooks
                ],
            )
            for m in matchers
        ]
        for event, matchers in (hooks or {}).items()
    }


class LauncherTransport(SubprocessCLITransport):
    """The SDK transport whose process is the launcher; capture right after spawn, refuse or own.

    Normal end (:meth:`close`): the SDK's close waits for the launcher, which exits after the
    CLI; then :meth:`JobKiller.release` closes this session's job / CLI / launcher duplicates,
    recording ``job_closed_on_release`` (msg-12507 N1 step 3). With no holder left, the job
    closes and ``KILL_ON_JOB_CLOSE`` ends what is still in it.
    """

    def __init__(
        self,
        prompt: Any,
        options: claude_agent_sdk.ClaudeAgentOptions,
        *,
        killer: JobKiller,
        launcher: Path,
        trial_dir: Path | None = None,
    ) -> None:
        super().__init__(prompt=prompt, options=options)
        self.killer = killer
        self.launcher = launcher
        self.trial_dir = trial_dir
        #: the refusal of :meth:`connect`, if any (also raised)
        self.refused: LauncherStartRefusedError | None = None

    def _refuse(self, stage: str, reclaim: str) -> LauncherStartRefusedError:
        self.refused = LauncherStartRefusedError(stage, reclaim)
        if self.trial_dir is not None:
            shutil.rmtree(self.trial_dir, ignore_errors=True)
        return self.refused

    async def connect(self) -> None:
        if self._process:
            return
        if self.killer.platform != "win32":
            raise self._refuse("not_windows", "nothing_started")
        if not self.launcher.is_file():
            raise self._refuse("launcher_missing", "nothing_started")
        try:
            await super().connect()
        except Exception:
            if self._process is None:
                raise self._refuse("launcher_not_started", "nothing_started") from None
            reclaim = await self._stop_launcher()
            raise self._refuse("connect_after_spawn", reclaim) from None
        if self.killer.capture(self._process):
            return
        if self.killer.abort == "not_run":
            # capture refused before it held the launcher (step 1): stop it through the SDK's
            # own process object instead; the job closes with the launcher's handle.
            reclaim = await self._stop_launcher()
        else:
            reclaim = _ABORT_TO_RECLAIM.get(self.killer.abort, "launcher_stop_failed")
        await self._close_pipes()
        self.killer.release()
        raise self._refuse(f"capture:{self.killer.capture_fail}", reclaim)

    async def _stop_launcher(self) -> str:
        proc = self._process
        if proc is None:
            return "nothing_started"
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            except Exception:
                return "launcher_stop_failed"
        with anyio.move_on_after(LAUNCHER_STOP_WAIT_S):
            await proc.wait()
        return "launcher_stopped" if proc.returncode is not None else "launcher_wait_timeout"

    async def _close_pipes(self) -> None:
        with contextlib.suppress(Exception):
            await super().close()

    async def close(self) -> None:
        try:
            await super().close()
        finally:
            self.killer.release()
            if self.trial_dir is not None:
                shutil.rmtree(self.trial_dir, ignore_errors=True)


@dataclass
class LaunchEntry:
    """What a caller passes on to ``ClaudeSDKClient(options=..., transport=...)``.

    Off: ``options`` is the caller's object itself and ``transport`` / ``killer`` are ``None``.
    """

    options: claude_agent_sdk.ClaudeAgentOptions
    transport: LauncherTransport | None = None
    killer: JobKiller | None = None


def _default_target(options: claude_agent_sdk.ClaudeAgentOptions) -> str:
    if options.cli_path is not None:
        return str(options.cli_path)
    return SubprocessCLITransport(prompt="", options=options)._find_cli()


def launch_entry(
    options: claude_agent_sdk.ClaudeAgentOptions,
    setting: LauncherSetting,
    *,
    trial_root: Path,
    target: str | Path | None = None,
    ack_timeout_ms: int = 10000,
    prompt: Any = "",
    killer_factory: Callable[[LauncherTrial], JobKiller] = JobKiller,
    _launcher_env: Mapping[str, str] | None = None,
) -> LaunchEntry:
    """Off: ``LaunchEntry(options)`` unchanged. On: the launcher route (msg-12505 §0).

    ``target`` is the real CLI the launcher starts; by default the one the SDK would have
    started (``options.cli_path`` or the SDK's own search). ``_launcher_env`` is for tests only
    (E5-style failure injection); a production caller never passes it, and without it every
    :data:`_NEUTRALISED` launcher variable is set empty.
    """
    if not setting.enabled:
        return LaunchEntry(options)
    assert setting.launcher is not None
    trial_root.mkdir(parents=True, exist_ok=True)
    trial = LauncherTrial(trial_root)
    killer = killer_factory(trial)
    env = {
        **options.env,
        **dict.fromkeys(_NEUTRALISED, ""),
        **trial.env(str(target or _default_target(options)), ack_timeout_ms),
        **(_launcher_env or {}),
    }
    opts = dataclasses.replace(
        options,
        cli_path=str(setting.launcher),
        env=env,
        hooks=hooks_intervening_on_cancel(options.hooks, killer),
    )
    transport = LauncherTransport(
        prompt, opts, killer=killer, launcher=setting.launcher, trial_dir=trial.dir
    )
    return LaunchEntry(opts, transport, killer)
