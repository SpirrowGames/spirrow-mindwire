"""T-daemon-venv-editable-install-points-at-slot r14: the venv-selecting env detector.

The detector and its production caller, the loop_runner refusal (PR-b2).
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

import spirrow_mindwire.loop_runner as loop_runner
from spirrow_mindwire.daemon_env import DAEMON_VENV_ENV_VARS, daemon_venv_env_leaks
from spirrow_mindwire.preflight import PREFLIGHT_REFUSED_EXIT_CODE

REPO = Path(__file__).resolve().parent.parent


def test_env_vars_mirror_the_powershell_list() -> None:
    text = (REPO / "deploy" / "DaemonPython.ps1").read_text(encoding="utf-8")
    m = re.search(r"^\$DaemonVenvEnvVars = @\((.*)\)$", text, re.M)
    assert m is not None
    names = tuple(re.findall(r"'([A-Z_]+)'", m.group(1)))
    assert names == DAEMON_VENV_ENV_VARS


def test_clean_env_has_no_leaks(tmp_path: Path) -> None:
    venv = tmp_path / "venv"
    env = {"PATH": os.pathsep.join([str(tmp_path / "bin"), str(tmp_path)])}
    assert daemon_venv_env_leaks(env, venv_root=venv) == []


@pytest.mark.parametrize("name", DAEMON_VENV_ENV_VARS)
def test_each_variable_is_a_leak_even_when_empty(name: str, tmp_path: Path) -> None:
    assert daemon_venv_env_leaks({name: ""}, venv_root=tmp_path / "venv") == [name]


def test_a_path_entry_under_the_venv_is_a_leak(tmp_path: Path) -> None:
    venv = tmp_path / "venv"
    env = {"PATH": os.pathsep.join([str(tmp_path / "other"), str(venv / "Scripts")])}
    assert daemon_venv_env_leaks(env, venv_root=venv) == ["PATH"]


def test_a_sibling_path_with_the_venv_as_prefix_is_not_a_leak(tmp_path: Path) -> None:
    venv = tmp_path / "venv"
    env = {"PATH": str(tmp_path / "venv-other" / "bin")}
    assert daemon_venv_env_leaks(env, venv_root=venv) == []


def test_conductor_mode_refuses_with_exit_13_before_settings(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(loop_runner, "daemon_venv_env_leaks", lambda: ["VIRTUAL_ENV"])

    def _no_settings() -> None:
        raise AssertionError("settings must not be loaded after the env refusal")

    monkeypatch.setattr(loop_runner, "load_settings", _no_settings)
    monkeypatch.setattr(sys, "argv", ["mindwire-loop", "--mode", "conductor"])
    with pytest.raises(SystemExit) as exc:
        loop_runner.main()
    assert exc.value.code == PREFLIGHT_REFUSED_EXIT_CODE
    out = capsys.readouterr().out
    assert "MINDWIRE_PREFLIGHT_REFUSED_PAYLOAD" in out
    assert '"check": "config"' in out
    assert "VIRTUAL_ENV" in out


def _drive_conductor_main_with_real_detector(monkeypatch: pytest.MonkeyPatch) -> list[bool]:
    """Gate PR-b r1 #10: undo the suite-wide bypass in conftest, so main() reads the real process
    environment through the real detector. Returns a list that gains an entry when main() got past
    the env check to settings loading (a settings failure is itself a config refusal, so the exit
    code alone cannot tell the two apart)."""
    monkeypatch.setattr(loop_runner, "daemon_venv_env_leaks", daemon_venv_env_leaks)
    reached: list[bool] = []

    def _settings() -> None:
        reached.append(True)
        raise RuntimeError("settings stub")

    monkeypatch.setattr(loop_runner, "load_settings", _settings)
    monkeypatch.setattr(sys, "argv", ["mindwire-loop", "--mode", "conductor"])
    with pytest.raises(SystemExit):
        loop_runner.main()
    return reached


def _clean_process_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in DAEMON_VENV_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("PATH", str(tmp_path / "bin"))


def test_real_detector_refuses_a_contaminated_process_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _clean_process_env(monkeypatch, tmp_path)
    monkeypatch.setenv("VIRTUAL_ENV", str(tmp_path / "venv"))
    reached = _drive_conductor_main_with_real_detector(monkeypatch)
    assert reached == []
    assert "VIRTUAL_ENV" in capsys.readouterr().out


def test_real_detector_passes_a_clean_process_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clean_process_env(monkeypatch, tmp_path)
    assert _drive_conductor_main_with_real_detector(monkeypatch) == [True]
