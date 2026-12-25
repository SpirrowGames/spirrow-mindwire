"""M-9i wrapper entry: off regression (R) and pre-spawn fail-closed branches (F)."""

from __future__ import annotations

from pathlib import Path

import pytest

from spirrow_mindwire.adapters._job_launcher import (
    LauncherEntryError,
    resolve_launcher_entry,
)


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
