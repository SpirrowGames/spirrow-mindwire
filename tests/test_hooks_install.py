"""T45 PR3 / D8': ``mindwire hooks install`` and ``mindwire hooks doctor``."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from spirrow_mindwire.cli import main as cli_main
from spirrow_mindwire.hooks import install as hi

ENV = {"MINDWIRE_MAGICKIT_MCP_URL": "http://magickit.invalid/mcp", "MINDWIRE_PROJECT": "proj"}


class Recorder:
    def __init__(self, returncode: int = 0) -> None:
        self.returncode = returncode
        self.calls: list[tuple[str, Path]] = []

    def __call__(self, command: str, cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append((command, cwd))
        return subprocess.CompletedProcess(command, self.returncode, "out", "err-detail")


def test_template_carries_only_the_placeholder() -> None:
    text = json.dumps(hi.load_template())
    assert hi.PLACEHOLDER in text
    assert "http" not in text


@pytest.mark.parametrize("raw", ["", "python", "python3", "py", "venv/bin/python", "./python"])
def test_relative_or_bare_interpreter_is_refused(raw: str) -> None:
    with pytest.raises(hi.InstallError):
        hi.interpreter_path(raw)


def test_install_keeps_the_symlink_path(tmp_path: Path) -> None:
    """D8': the venv path is written as-is, never resolved through its symlink."""
    target = Path(sys.executable)
    link = tmp_path / "venv" / "bin" / ("python.exe" if os.name == "nt" else "python")
    link.parent.mkdir(parents=True)
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks are not available to this user")
    settings = tmp_path / "settings.json"
    runner = Recorder()
    assert hi.install(settings, executable=str(link), runner=runner, out=io.StringIO()) == 0
    commands = hi.installed_commands(json.loads(settings.read_text(encoding="utf-8")))
    assert commands == [f'"{link.absolute().as_posix()}" -m {hi.MODULE}']


def test_install_verifies_the_exact_command_from_a_temp_cwd(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    runner = Recorder()
    hi.install(settings, executable=sys.executable, runner=runner, out=io.StringIO())
    ((command, cwd),) = runner.calls
    written = hi.installed_commands(json.loads(settings.read_text(encoding="utf-8")))[0]
    assert command == f"{written} --check"
    assert cwd != Path.cwd()
    assert not cwd.exists()  # the temporary cwd is removed afterwards


def test_install_writes_nothing_when_the_check_fails(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text('{"model": "x"}', encoding="utf-8")
    rc = hi.install(settings, executable=sys.executable, runner=Recorder(1), out=io.StringIO())
    assert rc == 1
    assert settings.read_text(encoding="utf-8") == '{"model": "x"}'


def test_install_keeps_other_settings_and_does_not_duplicate(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    other = {"hooks": [{"type": "command", "command": "echo other"}]}
    settings.write_text(json.dumps({"model": "x", "hooks": {"SessionStart": [other]}}), "utf-8")
    for _ in range(2):
        hi.install(settings, executable=sys.executable, runner=Recorder(), out=io.StringIO())
    data = json.loads(settings.read_text(encoding="utf-8"))
    assert data["model"] == "x"
    assert data["hooks"]["SessionStart"][0] == other
    assert len(data["hooks"]["SessionStart"]) == 2
    assert len(data["hooks"]["SessionEnd"]) == 1
    assert data["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"] == 5


def test_install_refuses_unreadable_settings(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    settings.write_text("[1]", encoding="utf-8")
    assert hi.install(settings, executable=sys.executable, runner=Recorder()) == 2
    assert settings.read_text(encoding="utf-8") == "[1]"


def test_doctor_reports_write_path_unverified(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    hi.install(settings, executable=sys.executable, runner=Recorder(), out=io.StringIO())
    runner = Recorder()
    out = io.StringIO()
    assert hi.doctor(settings, runner=runner, out=out) == 0
    ((command, _cwd),) = runner.calls
    assert command.endswith(" --check --read")
    assert hi.UNVERIFIED in out.getvalue()


def test_doctor_fails_when_not_installed_or_the_check_fails(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    assert hi.doctor(settings, runner=Recorder()) == 1
    hi.install(settings, executable=sys.executable, runner=Recorder(), out=io.StringIO())
    out = io.StringIO()
    assert hi.doctor(settings, runner=Recorder(1), out=out) == 1
    assert "FAILED" in out.getvalue()
    assert hi.UNVERIFIED in out.getvalue()


def test_installed_command_runs_from_another_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """End to end: the real command, run by the real shell from a temporary cwd."""
    for k, v in ENV.items():
        monkeypatch.setenv(k, v)
    settings = tmp_path / "settings.json"
    assert hi.install(settings, executable=sys.executable, out=io.StringIO()) == 0
    command = hi.installed_commands(json.loads(settings.read_text(encoding="utf-8")))[0]
    log = tmp_path / "hook.log"
    monkeypatch.setenv("MINDWIRE_HOOK_LOG", str(log))
    monkeypatch.delenv("MINDWIRE_MAGICKIT_MCP_URL")
    hook_input = json.dumps({"hook_event_name": "SessionStart", "session_id": "abc"})
    result = subprocess.run(
        command,
        shell=True,
        cwd=tmp_path,
        input=hook_input,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "failed=MINDWIRE_MAGICKIT_MCP_URL-unset" in log.read_text(encoding="utf-8")


def test_cli_wires_the_hooks_subcommand(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_main(["hooks", "doctor", "--settings", str(tmp_path / "none.json")])
    assert exc.value.code == 1
