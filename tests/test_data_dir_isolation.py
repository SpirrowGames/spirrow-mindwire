"""The suite never reaches the host's data folder (``tests/conftest.py``)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from spirrow_mindwire.config import DEFAULT_DATA_DIR, MindwireSettings
from spirrow_mindwire.gate_bootstrap_visibility import visibility_state_path
from spirrow_mindwire.pr_review_sweep.scheduled_cli import default_state_dir

_REPO = Path(__file__).resolve().parents[1]


def test_default_data_dir_is_not_the_hosts() -> None:
    real = Path.home() / "spirrow-mindwire-data"

    assert real != DEFAULT_DATA_DIR
    assert MindwireSettings().paths.data_dir == DEFAULT_DATA_DIR
    assert visibility_state_path().is_relative_to(DEFAULT_DATA_DIR)
    assert default_state_dir().is_relative_to(DEFAULT_DATA_DIR)


@pytest.mark.parametrize("variable_set", [True, False])
def test_a_run_writes_nothing_to_the_hosts_folder(tmp_path: Path, variable_set: bool) -> None:
    """Run the tests that polluted the live turn ledger, against a stand-in for the host."""
    host_home = tmp_path / "home"
    host_data = host_home / "spirrow-mindwire-data"
    host_data.mkdir(parents=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith("PYTEST_")}
    env["HOME"] = env["USERPROFILE"] = str(host_home)
    if variable_set:
        env["MINDWIRE_PATHS__DATA_DIR"] = str(host_data)

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-q",
            "-p",
            "no:cacheprovider",
            f"--basetemp={tmp_path / 'child'}",
            "tests/test_loop_runner.py",
        ],
        cwd=_REPO,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=300,
        check=False,
    )

    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert list(host_data.rglob("*")) == []
