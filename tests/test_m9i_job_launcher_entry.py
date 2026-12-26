"""M-9i wrapper entry: off regression (R) and pre-spawn fail-closed branches (F)."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.adapters._job_launcher import (
    LauncherEntryError,
    resolve_launcher_entry,
)
from spirrow_mindwire.adapters.claude_code_sdk import ClaudeCodeSdkAdapter, ClaudeCodeSdkSpawnError
from spirrow_mindwire.value_objects import Role


def _files(tmp_path: Path) -> tuple[Path, Path]:
    launcher = tmp_path / "launcher.exe"
    cli = tmp_path / "cli.exe"
    launcher.write_bytes(b"x")
    cli.write_bytes(b"x")
    return launcher, cli


@pytest.mark.parametrize("setting", [None, "off"])
def test_off_returns_none(tmp_path: Path, setting: str | None) -> None:
    launcher, cli = _files(tmp_path)
    assert resolve_launcher_entry(setting, launcher=launcher, target_cli=cli) is None
    # off never inspects the launcher, so a missing one does not matter either
    assert resolve_launcher_entry(setting, launcher=None, target_cli=None) is None


def test_on_routes_through_launcher(tmp_path: Path) -> None:
    launcher, cli = _files(tmp_path)
    entry = resolve_launcher_entry("on", launcher=launcher, target_cli=cli)
    assert entry is not None
    assert entry.cli_path == str(launcher)
    assert entry.env == {"M9H_TARGET": str(cli)}


@pytest.mark.parametrize("setting", ["ON", "true", "1", "", " on"])
def test_invalid_setting_refused(tmp_path: Path, setting: str) -> None:
    launcher, cli = _files(tmp_path)
    with pytest.raises(LauncherEntryError) as e:
        resolve_launcher_entry(setting, launcher=launcher, target_cli=cli)
    assert e.value.reason == "invalid_setting"


def test_on_never_falls_back(tmp_path: Path) -> None:
    launcher, cli = _files(tmp_path)
    launcher.unlink()  # built, then removed (msg-12507 F)
    for kwargs, reason in [
        ({"launcher": None, "target_cli": cli}, "launcher_unset"),
        ({"launcher": launcher, "target_cli": cli}, "launcher_missing"),
        ({"launcher": tmp_path, "target_cli": cli}, "launcher_missing"),
    ]:
        with pytest.raises(LauncherEntryError) as e:
            resolve_launcher_entry("on", **kwargs)  # type: ignore[arg-type]
        assert e.value.reason == reason
    launcher.write_bytes(b"x")
    with pytest.raises(LauncherEntryError) as e:
        resolve_launcher_entry("on", launcher=launcher, target_cli=tmp_path / "nope")
    assert e.value.reason == "target_missing"


class _NoClient:
    def __init__(self) -> None:
        self.options: list[object] = []

    def __call__(self, options: object) -> object:
        self.options.append(options)
        raise RuntimeError("stop after options are built")


def _spawn(adapter: ClaudeCodeSdkAdapter) -> None:
    import asyncio

    from spirrow_mindwire.ports import SpawnContext
    from spirrow_mindwire.value_objects import ThreadRef

    async def _noop(_x: object) -> None:
        return None

    ctx = SpawnContext(
        on_reply=_noop, on_event_log=_noop, own_role=Role.IMPLEMENTER, own_instance_id="i"
    )
    ref = ThreadRef(project_id="p", thread_id="01JTHREAD", chatroom_uri="mc://t/1")
    asyncio.run(adapter.spawn(ref, Role.IMPLEMENTER, ctx))


def test_adapter_off_keeps_cli_path(tmp_path: Path) -> None:
    launcher, cli = _files(tmp_path)
    factory: Any = _NoClient()
    adapter = ClaudeCodeSdkAdapter(
        cwd=tmp_path, cli_path=cli, client_factory=factory, job_launcher_path=launcher
    )
    with pytest.raises(ClaudeCodeSdkSpawnError):
        _spawn(adapter)
    assert len(factory.options) == 1
    opts = factory.options[0]
    assert str(opts.cli_path) == str(cli)
    assert "M9H_TARGET" not in opts.env


def test_adapter_on_routes_cli_path_through_launcher(tmp_path: Path) -> None:
    launcher, cli = _files(tmp_path)
    factory: Any = _NoClient()
    adapter = ClaudeCodeSdkAdapter(
        cwd=tmp_path,
        cli_path=cli,
        client_factory=factory,
        job_launcher="on",
        job_launcher_path=launcher,
    )
    with pytest.raises(ClaudeCodeSdkSpawnError):
        _spawn(adapter)
    opts = factory.options[0]
    assert str(opts.cli_path) == str(launcher)
    assert opts.env["M9H_TARGET"] == str(cli)


@pytest.mark.parametrize("which", ["launcher_missing", "invalid_setting"])
def test_adapter_on_missing_launcher_starts_nothing(tmp_path: Path, which: str) -> None:
    """F: an unusable explicit "on" builds no client at all, so no default CLI starts."""
    launcher, cli = _files(tmp_path)
    launcher.unlink()
    factory: Any = _NoClient()
    adapter = ClaudeCodeSdkAdapter(
        cwd=tmp_path,
        cli_path=cli,
        client_factory=factory,
        job_launcher="on" if which == "launcher_missing" else "yes",
        job_launcher_path=launcher,
    )
    with pytest.raises(LauncherEntryError) as info:
        _spawn(adapter)
    assert info.value.reason == which
    assert factory.options == []


def _implementer(tmp_path: Path, **kw: Any) -> Any:
    from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter
    from spirrow_mindwire.obligations import load_manifest

    return ImplementerSdkAdapter(
        cwd=tmp_path,
        obligations=load_manifest(),
        inference_base_url="https://api.anthropic.com",
        **kw,
    )


def test_implementer_off_keeps_cli_path(tmp_path: Path) -> None:
    launcher, cli = _files(tmp_path)
    options = _implementer(tmp_path, cli_path=cli, job_launcher_path=launcher)._make_options()
    assert options.cli_path == str(cli)
    assert "M9H_TARGET" not in options.env


def test_implementer_on_routes_cli_path_through_launcher(tmp_path: Path) -> None:
    launcher, cli = _files(tmp_path)
    adapter = _implementer(tmp_path, cli_path=cli, job_launcher="on", job_launcher_path=launcher)
    options = adapter._make_options()
    assert options.cli_path == str(launcher)
    assert options.env["M9H_TARGET"] == str(cli)


@pytest.mark.parametrize("which", ["launcher_missing", "invalid_setting", "target_missing"])
def test_implementer_on_unusable_refuses(tmp_path: Path, which: str) -> None:
    """F: no options are produced, so ``spawn`` never reaches ``_build_client``."""
    launcher, cli = _files(tmp_path)
    if which == "launcher_missing":
        launcher.unlink()
    if which == "target_missing":
        cli.unlink()
    adapter = _implementer(
        tmp_path,
        cli_path=cli,
        job_launcher="yes" if which == "invalid_setting" else "on",
        job_launcher_path=launcher,
    )
    with pytest.raises(LauncherEntryError) as info:
        adapter._make_options()
    assert info.value.reason == which


# ---------------------------------------------------------------------- F at the spawn (C2)

needs_windows = pytest.mark.skipif(sys.platform != "win32", reason="CreateProcess semantics")


def _fake_cli(tmp_path: Path) -> tuple[Path, Path]:
    """A CLI stand-in that leaves a marker when (and only when) the OS actually starts it."""
    marker = tmp_path / "started.txt"
    cli = tmp_path / "fakecli.bat"
    cli.write_text(f'@echo started> "{marker}"\r\n@exit /b 3\r\n', encoding="ascii")
    return cli, marker


@needs_windows
def test_spawn_positive_control_default_path_starts_the_fake_cli(tmp_path: Path) -> None:
    """Obj-38-2: the same setup on the default path really starts the fake CLI (marker shows).

    Without this control, the marker's absence in the refusal test could mean the fake CLI
    never runs at all.
    """
    cli, marker = _fake_cli(tmp_path)
    adapter = ClaudeCodeSdkAdapter(cwd=tmp_path, cli_path=cli, spawn_timeout_seconds=30)
    with pytest.raises(ClaudeCodeSdkSpawnError):
        _spawn(adapter)  # the fake CLI exits 3 instead of speaking the protocol
    assert marker.exists()


@needs_windows
def test_spawn_os_refuses_launcher_does_not_fall_back(tmp_path: Path) -> None:
    """F: "on" with a launcher the OS refuses to execute fails the spawn; the default CLI
    (here the fake CLI, also the target) is never started instead."""
    cli, marker = _fake_cli(tmp_path)
    launcher = tmp_path / "launcher.exe"
    launcher.write_bytes(b"not a PE image")
    adapter = ClaudeCodeSdkAdapter(
        cwd=tmp_path,
        cli_path=cli,
        job_launcher="on",
        job_launcher_path=launcher,
        spawn_timeout_seconds=30,
    )
    with pytest.raises(ClaudeCodeSdkSpawnError) as info:
        _spawn(adapter)
    assert "Failed to start" in str(info.value)
    assert not marker.exists()
