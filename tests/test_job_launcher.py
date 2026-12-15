"""M-9i production entry (``spirrow_mindwire.adapters.job_launcher``): setting, F, cancel, off.

Design msg-12505 / msg-12507 (thread T-agent-context-redaction-and-post-chokepoint). Every test
here runs on every platform: the launcher's kernel side is the injected :class:`JobKiller`
stub, and the "OS refused to start it" case uses a file that is not a program.

The default-CLI check (msg-12507 F, Obj-38-2) records every process start at the SDK's own
spawn call (``anyio.open_process``), so a process that exits at once is still seen; the control
:func:`test_spawn_recorder_sees_a_default_cli_start` shows the recorder catches the default
CLI when the SDK does start it.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any, cast

import anyio
import pytest
from claude_agent_sdk import ClaudeAgentOptions, CLIConnectionError, HookMatcher
from claude_agent_sdk._internal.transport.subprocess_cli import SubprocessCLITransport

from spirrow_mindwire.adapters import job_launcher as jl
from spirrow_mindwire.adapters._session_isolation import session_isolation_kwargs
from spirrow_mindwire.adapters.job_session import JobKiller, LauncherTrial

ROOT = Path(__file__).resolve().parents[1]


# --------------------------------------------------------------------------- setting


@pytest.mark.parametrize("value", [None, "off"])
def test_off_values(value: object) -> None:
    assert jl.parse_launcher_setting(value) == jl.LauncherSetting()
    assert not jl.parse_launcher_setting(value).enabled


@pytest.mark.parametrize("value", [r"C:\x\m9h_launcher.exe", "C:/x/L.EXE", Path(r"C:\x\a.exe")])
def test_on_values(value: object) -> None:
    s = jl.parse_launcher_setting(value)
    assert s.enabled and s.launcher == Path(str(value))


@pytest.mark.parametrize(
    "value",
    ["", "on", "true", "OFF", "m9h_launcher.exe", r"C:\x\launcher", r" C:\x\a.exe", 1, True, []],
)
def test_invalid_setting_is_refused_without_echoing_it(value: object) -> None:
    with pytest.raises(jl.LauncherSettingError) as ei:
        jl.parse_launcher_setting(value)
    assert repr(value) not in str(ei.value) or value == ""


# --------------------------------------------------------------------------- off path


def test_off_returns_the_options_unchanged(tmp_path: Path) -> None:
    opts = ClaudeAgentOptions(cli_path="C:/cli/claude.exe", env={"A": "1"})
    entry = jl.launch_entry(opts, jl.LauncherSetting(), trial_root=tmp_path / "t")
    assert entry.options is opts
    assert entry.transport is None and entry.killer is None
    assert not (tmp_path / "t").exists()


def test_nothing_lifts_kill_on_job_close() -> None:
    for rel in ("job_launcher.py", "job_session.py"):
        text = (ROOT / "src" / "spirrow_mindwire" / "adapters" / rel).read_text(encoding="utf-8")
        code = text.split('"""', 2)[2]  # the module docstring names the call; the code must not
        assert "SetInformationJobObject" not in code


# --------------------------------------------------------------------------- on: the entry


async def _noop_cb(_d: Any, _t: str | None, _c: Any) -> dict[str, Any]:
    return {}


def test_on_entry_routes_through_the_launcher(tmp_path: Path, monkeypatch: Any) -> None:
    monkeypatch.setenv("M9H_TEST_FAIL", "job_create")  # inherited by the SDK; must be neutralised
    matcher = HookMatcher(matcher="Read", hooks=[cast(Any, _noop_cb)], timeout=7)
    opts = ClaudeAgentOptions(
        cli_path="C:/cli/claude.exe", env={"A": "1"}, hooks={"PostToolUse": [matcher]}
    )
    launcher = tmp_path / "m9h_launcher.exe"
    entry = jl.launch_entry(opts, jl.LauncherSetting(launcher), trial_root=tmp_path / "t")
    assert entry.transport is not None and entry.killer is not None
    assert entry.options.cli_path == str(launcher)
    env = entry.options.env
    assert env["A"] == "1" and env["M9H_TARGET"] == "C:/cli/claude.exe"
    assert env["M9H_NONCE"] == entry.killer.trial.nonce
    assert env["M9H_DIR"] == str(entry.killer.trial.dir)
    for k in ("M9H_TEST_FAIL", "M9H_TEST_FAIL_TERMINATE", "M9H_SELFTEST", "M9H_TARGET_ARGS"):
        assert env[k] == ""
    (m,) = entry.options.hooks["PostToolUse"]  # type: ignore[index]
    assert m.matcher == "Read" and m.timeout == 7 and m.hooks[0] is not _noop_cb
    # the caller's options object is left as it was
    assert opts.cli_path == "C:/cli/claude.exe" and opts.hooks["PostToolUse"][0] is matcher  # type: ignore[index]
    assert "M9H_DIR" not in opts.env


def test_on_entry_keeps_session_isolation(tmp_path: Path) -> None:
    opts = ClaudeAgentOptions(cli_path="C:/cli/claude.exe", **session_isolation_kwargs())
    entry = jl.launch_entry(opts, jl.LauncherSetting(tmp_path / "L.exe"), trial_root=tmp_path / "t")
    assert entry.options.setting_sources == [] and entry.options.strict_mcp_config is True


# --------------------------------------------------------------------------- F: refusals


class Spawns:
    """Records every process start at the SDK's spawn call, then lets it through (or not)."""

    def __init__(self, monkeypatch: Any, *, through: bool) -> None:
        self.argv0: list[str] = []
        real = anyio.open_process

        async def rec(cmd: Any, *a: Any, **kw: Any) -> Any:
            self.argv0.append(str(cmd[0]))
            if not through:
                raise RuntimeError("recorded, not started")
            return await real(cmd, *a, **kw)

        monkeypatch.setattr(anyio, "open_process", rec)
        monkeypatch.setenv("CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK", "1")


class StubKiller(JobKiller):
    """``capture`` answers as configured; ``release`` / ``intervene`` are counted."""

    def __init__(
        self, trial: LauncherTrial, *, ok: bool = True, fail: str = "no_record", abort: str = "ok"
    ) -> None:
        super().__init__(trial, platform="win32")
        self._ok, self._f, self._a = ok, fail, abort
        self.captured = 0
        self.releases = 0
        self.interventions = 0
        self.events: list[str] | None = None

    def capture(self, anyio_process: Any) -> bool:
        self.captured += 1
        if self._ok:
            self.capture_fail = ""
            return True
        self.capture_fail = self._f
        self.abort = self._a
        return False

    def release(self) -> None:
        self.releases += 1
        super().release()

    async def intervene(self) -> None:
        self.interventions += 1
        if self.events is not None:
            self.events.append("intervene")


def _entry(tmp_path: Path, launcher: Path, **stub: Any) -> jl.LaunchEntry:
    opts = ClaudeAgentOptions(cli_path=str(tmp_path / "default-cli.exe"))
    return jl.launch_entry(
        opts,
        jl.LauncherSetting(launcher),
        trial_root=tmp_path / "t",
        killer_factory=lambda trial: StubKiller(trial, **stub),
    )


def test_spawn_recorder_sees_a_default_cli_start(tmp_path: Path, monkeypatch: Any) -> None:
    """Control (Obj-38-2): with the launcher off, the SDK's start of the default CLI is seen."""
    sp = Spawns(monkeypatch, through=False)
    opts = ClaudeAgentOptions(cli_path=str(tmp_path / "default-cli.exe"))
    entry = jl.launch_entry(opts, jl.LauncherSetting(), trial_root=tmp_path / "t")
    with pytest.raises(CLIConnectionError):
        asyncio.run(SubprocessCLITransport(prompt="", options=entry.options).connect())
    assert sp.argv0 == [str(tmp_path / "default-cli.exe")]


def test_not_windows_starts_nothing(tmp_path: Path, monkeypatch: Any) -> None:
    sp = Spawns(monkeypatch, through=False)
    launcher = tmp_path / "L.exe"
    launcher.write_bytes(b"MZ")
    entry = _entry(tmp_path, launcher)
    assert entry.killer is not None and entry.transport is not None
    entry.killer.platform = "linux"
    with pytest.raises(jl.LauncherStartRefusedError) as ei:
        asyncio.run(entry.transport.connect())
    assert (ei.value.stage, ei.value.reclaim) == ("not_windows", "nothing_started")
    assert sp.argv0 == []


def test_launcher_missing_starts_nothing(tmp_path: Path, monkeypatch: Any) -> None:
    sp = Spawns(monkeypatch, through=False)
    launcher = tmp_path / "L.exe"
    launcher.write_bytes(b"MZ")
    entry = _entry(tmp_path, launcher)
    launcher.unlink()  # built, then gone before the start (msg-12507 F)
    assert entry.transport is not None and entry.killer is not None
    trial_dir = entry.killer.trial.dir
    with pytest.raises(jl.LauncherStartRefusedError) as ei:
        asyncio.run(entry.transport.connect())
    assert (ei.value.stage, ei.value.reclaim) == ("launcher_missing", "nothing_started")
    assert sp.argv0 == []
    assert entry.killer.captured == 0  # type: ignore[attr-defined]
    assert not trial_dir.exists()


def test_os_refusing_the_launcher_starts_no_default_cli(tmp_path: Path, monkeypatch: Any) -> None:
    """A file that is not a program at ``cli_path``: the OS refuses, nothing else is started."""
    sp = Spawns(monkeypatch, through=True)
    launcher = tmp_path / "L.exe"
    launcher.write_text("this is not a program\n", encoding="ascii")
    entry = _entry(tmp_path, launcher)
    assert entry.transport is not None and entry.killer is not None
    with pytest.raises(jl.LauncherStartRefusedError) as ei:
        asyncio.run(entry.transport.connect())
    assert (ei.value.stage, ei.value.reclaim) == ("launcher_not_started", "nothing_started")
    assert sp.argv0 == [str(launcher)]  # the launcher was tried, and only the launcher
    assert entry.killer.captured == 0  # type: ignore[attr-defined]


class FakeProc:
    def __init__(self, *, dies: bool = True) -> None:
        self.returncode: int | None = None
        self.dies = dies
        self.killed = 0
        self.stdin = self.stdout = self.stderr = None

    def kill(self) -> None:
        self.killed += 1
        if self.dies:
            self.returncode = 1

    async def wait(self) -> int | None:
        while self.returncode is None:
            await anyio.sleep(0.01)
        return self.returncode


def _spawned(monkeypatch: Any, proc: FakeProc, *, raise_after: bool = False) -> None:
    async def connect(self: SubprocessCLITransport) -> None:
        self._process = proc  # type: ignore[assignment]
        if raise_after:
            raise RuntimeError("stream setup failed")

    monkeypatch.setattr(SubprocessCLITransport, "connect", connect)


@pytest.mark.parametrize(
    ("abort", "reclaim"),
    [
        ("ok", "launcher_stopped"),
        ("terminate_failed", "launcher_stop_failed"),
        ("wait_timeout", "launcher_wait_timeout"),
    ],
)
def test_capture_refusal_after_the_launcher_was_held(
    tmp_path: Path, monkeypatch: Any, abort: str, reclaim: str
) -> None:
    """Steps 2..5 refused: JobKiller's own msg-12285 order ran; its result is the reclaim."""
    launcher = tmp_path / "L.exe"
    launcher.write_bytes(b"MZ")
    proc = FakeProc()
    proc.returncode = 0
    _spawned(monkeypatch, proc)
    entry = _entry(tmp_path, launcher, ok=False, fail="no_accepted", abort=abort)
    assert entry.transport is not None and entry.killer is not None
    with pytest.raises(jl.LauncherStartRefusedError) as ei:
        asyncio.run(entry.transport.connect())
    assert (ei.value.stage, ei.value.reclaim) == ("capture:no_accepted", reclaim)
    assert entry.killer.releases == 1  # type: ignore[attr-defined]
    assert proc.killed == 0  # JobKiller stopped it, not this transport


@pytest.mark.parametrize(
    ("dies", "reclaim"), [(True, "launcher_stopped"), (False, "launcher_wait_timeout")]
)
def test_capture_refusal_before_the_launcher_was_held(
    tmp_path: Path, monkeypatch: Any, dies: bool, reclaim: str
) -> None:
    """Step 1 refused (no launcher duplicate): the transport stops the launcher itself."""
    monkeypatch.setattr(jl, "LAUNCHER_STOP_WAIT_S", 0.1)
    launcher = tmp_path / "L.exe"
    launcher.write_bytes(b"MZ")
    proc = FakeProc(dies=dies)
    _spawned(monkeypatch, proc)
    entry = _entry(tmp_path, launcher, ok=False, fail="no_popen", abort="not_run")
    assert entry.transport is not None
    with pytest.raises(jl.LauncherStartRefusedError) as ei:
        asyncio.run(entry.transport.connect())
    assert (ei.value.stage, ei.value.reclaim) == ("capture:no_popen", reclaim)
    assert proc.killed >= 1
    if not dies:
        proc.returncode = 1  # let the test's own teardown finish


def test_failure_after_spawn_stops_the_launcher(tmp_path: Path, monkeypatch: Any) -> None:
    launcher = tmp_path / "L.exe"
    launcher.write_bytes(b"MZ")
    proc = FakeProc()
    _spawned(monkeypatch, proc, raise_after=True)
    entry = _entry(tmp_path, launcher)
    assert entry.transport is not None and entry.killer is not None
    with pytest.raises(jl.LauncherStartRefusedError) as ei:
        asyncio.run(entry.transport.connect())
    assert (ei.value.stage, ei.value.reclaim) == ("connect_after_spawn", "launcher_stopped")
    assert proc.killed == 1
    assert entry.killer.captured == 0  # type: ignore[attr-defined]


def test_accepted_capture_then_close_releases_once(tmp_path: Path, monkeypatch: Any) -> None:
    launcher = tmp_path / "L.exe"
    launcher.write_bytes(b"MZ")
    proc = FakeProc()
    _spawned(monkeypatch, proc)
    entry = _entry(tmp_path, launcher)
    assert entry.transport is not None and entry.killer is not None
    trial_dir = entry.killer.trial.dir

    async def go() -> None:
        assert entry.transport is not None
        await entry.transport.connect()
        assert entry.transport.refused is None
        proc.returncode = 0  # the launcher exited after the CLI (normal end)
        await entry.transport.close()

    asyncio.run(go())
    assert entry.killer.captured == 1  # type: ignore[attr-defined]
    assert entry.killer.releases == 1  # type: ignore[attr-defined]
    assert not trial_dir.exists()


# --------------------------------------------------------------------------- cancel wrapper


def test_cancel_reaps_then_intervenes_then_reraises(tmp_path: Path) -> None:
    events: list[str] = []
    killer = StubKiller(LauncherTrial(tmp_path))
    killer.events = events

    async def shim(_d: Any, _t: str | None, _c: Any) -> dict[str, Any]:
        try:
            await asyncio.sleep(10)
            return {}
        finally:
            events.append("shim_reaped")

    hooks = jl.hooks_intervening_on_cancel(
        {"PostToolUse": [HookMatcher(hooks=[cast(Any, shim)])]}, killer
    )
    cb: Any = hooks["PostToolUse"][0].hooks[0]

    async def go() -> None:
        t = asyncio.ensure_future(cb({}, None, None))
        await asyncio.sleep(0.01)
        t.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t
        events.append("reraised")

    asyncio.run(go())
    assert events == ["shim_reaped", "intervene", "reraised"]
    assert killer.interventions == 1


@pytest.mark.parametrize("outcome", ["return", "error"])
def test_no_intervention_without_a_cancellation(tmp_path: Path, outcome: str) -> None:
    killer = StubKiller(LauncherTrial(tmp_path))

    async def shim(_d: Any, _t: str | None, _c: Any) -> dict[str, Any]:
        if outcome == "error":
            raise ValueError("x")
        return {"ok": 1}

    cb: Any = jl.hooks_intervening_on_cancel(
        {"PostToolUse": [HookMatcher(hooks=[cast(Any, shim)])]}, killer
    )["PostToolUse"][0].hooks[0]
    if outcome == "error":
        with pytest.raises(ValueError):
            asyncio.run(cb({}, None, None))
    else:
        assert asyncio.run(cb({}, None, None)) == {"ok": 1}
    assert killer.interventions == 0


def test_no_hooks_stays_empty(tmp_path: Path) -> None:
    assert jl.hooks_intervening_on_cancel(None, StubKiller(LauncherTrial(tmp_path))) == {}


# --------------------------------------------------------------------------- N1 step 3 record


class _CloseOps:
    def __init__(self, answer: bool | None) -> None:
        self.answer = answer
        self.closed: list[int] = []

    def close(self, h: int) -> bool | None:
        self.closed.append(h)
        return self.answer


@pytest.mark.parametrize(("answer", "want"), [(True, 1), (None, 1), (False, 0)])
def test_release_records_whether_the_job_duplicate_was_closed(
    tmp_path: Path, answer: bool | None, want: int
) -> None:
    k = JobKiller(LauncherTrial(tmp_path), ops=_CloseOps(answer))
    k.job, k.cli, k.launcher = 11, 12, 13
    k.release()
    k.release()
    assert k.job_closed_on_release == want
    assert sorted(k.ops.closed) == [11, 12, 13]  # each exactly once


def test_release_without_a_job_duplicate_records_minus_one(tmp_path: Path) -> None:
    k = JobKiller(LauncherTrial(tmp_path), ops=_CloseOps(True))
    k.release()
    assert k.job_closed_on_release == -1
