"""T45 PR3 / D8': ``mindwire hooks install`` and ``mindwire hooks doctor``."""

from __future__ import annotations

import io
import json
import os
import shlex
import shutil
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
        self.calls: list[tuple[list[str], Path]] = []

    def __call__(self, argv: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
        self.calls.append((argv, cwd))
        return subprocess.CompletedProcess(argv, self.returncode, "out", "err-detail")


def _posix_shell() -> str | None:
    """The shell Claude Code is assumed to hand hook commands to: sh, or Git Bash on Windows."""
    if os.name != "nt":
        return shutil.which("sh")
    git = shutil.which("git")
    if git is None:
        return None
    for root in Path(git).resolve().parents:
        candidate = root / "bin" / "bash.exe"
        if candidate.is_file():
            return str(candidate)
    return None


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
    assert commands == [f"{shlex.quote(link.absolute().as_posix())} -m {hi.MODULE}"]


def test_install_verifies_the_exact_command_from_a_temp_cwd(tmp_path: Path) -> None:
    settings = tmp_path / "settings.json"
    runner = Recorder()
    hi.install(settings, executable=sys.executable, runner=runner, out=io.StringIO())
    ((argv, cwd),) = runner.calls
    written = hi.installed_commands(json.loads(settings.read_text(encoding="utf-8")))[0]
    assert argv == [*shlex.split(written), "--check"]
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
    ((argv, _cwd),) = runner.calls
    assert argv[1:] == ["-m", hi.MODULE, "--check", "--read"]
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
    shell = _posix_shell()
    if shell is None:
        pytest.skip("no POSIX shell (sh / Git Bash) available")
    result = subprocess.run(
        [shell, "-c", command],
        cwd=tmp_path,
        input=hook_input,
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert "failed=MINDWIRE_MAGICKIT_MCP_URL-unset" in log.read_text(encoding="utf-8")


def test_install_keeps_unrelated_children_of_a_shared_entry(tmp_path: Path) -> None:
    """Obj r1-1: only our child hooks go; the matcher and an unrelated sibling stay."""
    settings = tmp_path / "settings.json"
    ours = {"type": "command", "command": f"/old/python -m {hi.MODULE}"}
    other = {"type": "command", "command": "echo other"}
    shared = {"matcher": "startup", "hooks": [ours, other]}
    settings.write_text(json.dumps({"hooks": {"SessionStart": [shared]}}), "utf-8")
    hi.install(settings, executable=sys.executable, runner=Recorder(), out=io.StringIO())
    start = json.loads(settings.read_text(encoding="utf-8"))["hooks"]["SessionStart"]
    assert start[0] == {"matcher": "startup", "hooks": [other]}
    assert len(start) == 2
    assert hi.installed_commands({"hooks": {"SessionStart": start}}) == [
        hi.hook_command(Path(sys.executable).absolute())
    ]


@pytest.mark.parametrize(
    "command",
    [
        f'"/venv/bin/python" -m {hi.MODULE} < /tmp/session.json; true',
        f"/venv/bin/python -m {hi.MODULE}; true",
        f"/usr/local/bin/wrapper.sh {hi.MODULE}",
        f"$(echo /venv/bin/python) -m {hi.MODULE}",
        f"python -m {hi.MODULE}",
        f"'/venv/bin/python -m {hi.MODULE}",
    ],
)
def test_doctor_never_runs_an_unsupported_command(tmp_path: Path, command: str) -> None:
    """Obj r1-2: anything but the exact installed form is reported, never executed."""
    settings = tmp_path / "settings.json"
    entry = {"hooks": [{"type": "command", "command": command}]}
    settings.write_text(json.dumps({"hooks": {"SessionStart": [entry]}}), "utf-8")
    runner = Recorder()
    out = io.StringIO()
    assert hi.hook_argv(command) is None
    assert hi.doctor(settings, runner=runner, out=out) == 1
    assert runner.calls == []
    assert "UNSUPPORTED (not executed" in out.getvalue()


def test_real_shell_keeps_metacharacters_literal(tmp_path: Path) -> None:
    """Obj r1-3: a path with $var, backticks, quotes and spaces reaches the shell literally."""
    shell = _posix_shell()
    if shell is None:
        pytest.skip("no POSIX shell (sh / Git Bash) available")
    name = "venv $blue `echo x` $(echo y) it's" + ("" if os.name == "nt" else ' "q"')
    fake = tmp_path / name / "bin" / "python"
    fake.parent.mkdir(parents=True)
    fake.write_text('#!/bin/sh\nprintf \'%s\\n\' "$@" > "$OUT"\n', encoding="utf-8")
    fake.chmod(0o755)
    command = hi.hook_command(fake)
    assert hi.hook_argv(command) == [fake.as_posix(), "-m", hi.MODULE]
    out = tmp_path / "argv.txt"
    result = subprocess.run(
        [shell, "-c", command],
        cwd=tmp_path,
        env={**os.environ, "OUT": str(out), "blue": "WRONG"},
        text=True,
        capture_output=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert out.read_text(encoding="utf-8").splitlines() == ["-m", hi.MODULE]


def test_cli_wires_the_hooks_subcommand(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        cli_main(["hooks", "doctor", "--settings", str(tmp_path / "none.json")])
    assert exc.value.code == 1
