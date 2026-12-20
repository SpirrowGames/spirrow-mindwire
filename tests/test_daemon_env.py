"""T-daemon-venv-editable-install-points-at-slot r14: refuse an inherited venv environment."""

from __future__ import annotations

import os

import pytest

from spirrow_mindwire import loop_runner
from spirrow_mindwire.daemon_env import VENV_SELECTING_VARS, inherited_venv_env_problems
from spirrow_mindwire.preflight import PREFLIGHT_REFUSED_EXIT_CODE

VENV = r"C:\Users\x\spirrow-mindwire-daemon\.venv"


def test_clean_environment_has_no_problems() -> None:
    env = {"PATH": os.pathsep.join([r"C:\Windows", r"C:\Users\x\spirrow-mindwire-daemon\.venvX"])}
    assert inherited_venv_env_problems(env, VENV) == []


@pytest.mark.parametrize("name", VENV_SELECTING_VARS)
def test_each_selecting_variable_is_refused_even_empty(name: str) -> None:
    assert inherited_venv_env_problems({name: ""}, VENV) == [f"{name} is set"]


@pytest.mark.parametrize(
    "entry",
    [
        r"C:\Users\x\spirrow-mindwire-daemon\.venv\Scripts",
        r"c:/users/x/spirrow-mindwire-daemon/.venv/scripts/",
        VENV,
    ],
)
def test_path_entry_under_the_daemon_venv_is_refused(entry: str) -> None:
    env = {"PATH": os.pathsep.join([r"C:\Windows", entry])}
    problems = inherited_venv_env_problems(env, VENV)
    assert len(problems) == 1
    assert problems[0].startswith("PATH has an entry under the daemon venv")


def test_conductor_main_checks_before_settings() -> None:
    from pathlib import Path

    src = (Path(__file__).resolve().parents[1] / "src/spirrow_mindwire/loop_runner.py").read_text(
        encoding="utf-8"
    )
    main = src[src.index("def main() -> None:") :]
    assert main.index("inherited_venv_env_problems(") < main.index("settings = load_settings()")


def test_conductor_main_refuses_an_inherited_venv_env(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(loop_runner, "inherited_venv_env_problems", inherited_venv_env_problems)
    monkeypatch.setenv("VIRTUAL_ENV", VENV)
    monkeypatch.setattr("sys.argv", ["mindwire-loop", "--mode", "conductor"])

    def _must_not_load() -> None:
        raise AssertionError("settings loaded after an inherited venv env")

    monkeypatch.setattr(loop_runner, "load_settings", _must_not_load)
    with pytest.raises(SystemExit) as ei:
        loop_runner.main()
    assert ei.value.code == PREFLIGHT_REFUSED_EXIT_CODE
    out = capsys.readouterr().out
    assert '"check": "daemon_env"' in out
    assert "VIRTUAL_ENV is set" in out
