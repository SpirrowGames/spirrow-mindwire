"""M-9i F (pre-launch part): the opt-in setting and the refusals before anything is started.

Thread T-agent-context-redaction-and-post-chokepoint, Bohr msg-12505 / msg-12507, go msg-12508.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from spirrow_mindwire.adapters._job_launcher import (
    PRE_LAUNCH_STAGES,
    JobLauncherRefusedError,
    JobLauncherSetting,
    LaunchPlan,
    plan_launch,
)


def _files(tmp_path: Path) -> tuple[Path, Path]:
    launcher = tmp_path / "m9h_launcher.exe"
    launcher.write_bytes(b"x")
    target = tmp_path / "claude.exe"
    target.write_bytes(b"x")
    return launcher, target


def test_default_setting_is_off_and_plans_nothing(tmp_path: Path) -> None:
    s = JobLauncherSetting()
    assert not s.enabled
    assert plan_launch(s, target_cli=tmp_path / "x", trial_root=tmp_path, platform="win32") is None
    assert not any(tmp_path.iterdir())  # off creates no trial directory


@pytest.mark.parametrize("mode", ["ON", "Off", "", " on", "true", True, 1, None, "enabled"])
def test_parse_refuses_anything_but_off_or_on(mode: object, tmp_path: Path) -> None:
    with pytest.raises(JobLauncherRefusedError) as e:
        JobLauncherSetting.parse(mode, tmp_path / "l.exe")
    assert e.value.stage == "invalid_setting"


@pytest.mark.parametrize("path", [None, "", 3])
def test_parse_on_without_a_launcher_path_refuses(path: object) -> None:
    with pytest.raises(JobLauncherRefusedError) as e:
        JobLauncherSetting.parse("on", path)
    assert e.value.stage == "invalid_setting"


def test_parse_off_ignores_the_path() -> None:
    assert JobLauncherSetting.parse("off", "whatever") == JobLauncherSetting()


def _refused(setting: JobLauncherSetting, target: Path, root: Path, platform: str) -> str:
    with pytest.raises(JobLauncherRefusedError) as e:
        plan_launch(setting, target_cli=target, trial_root=root, platform=platform)
    assert e.value.stage in PRE_LAUNCH_STAGES
    return e.value.stage


def test_on_refuses_off_windows(tmp_path: Path) -> None:
    launcher, target = _files(tmp_path)
    s = JobLauncherSetting.parse("on", launcher)
    assert _refused(s, target, tmp_path / "t", "linux") == "not_windows"


def test_on_refuses_a_missing_launcher(tmp_path: Path) -> None:
    launcher, target = _files(tmp_path)
    launcher.unlink()
    s = JobLauncherSetting.parse("on", launcher)
    assert _refused(s, target, tmp_path / "t", "win32") == "launcher_missing"


def test_on_refuses_a_directory_as_launcher(tmp_path: Path) -> None:
    _l, target = _files(tmp_path)
    s = JobLauncherSetting.parse("on", tmp_path)
    assert _refused(s, target, tmp_path / "t", "win32") == "launcher_missing"


def test_on_refuses_a_relative_or_missing_target(tmp_path: Path) -> None:
    launcher, _target = _files(tmp_path)
    s = JobLauncherSetting.parse("on", launcher)
    assert _refused(s, Path("claude"), tmp_path / "t", "win32") == "target_not_absolute"
    assert _refused(s, tmp_path / "nope.exe", tmp_path / "t", "win32") == "target_missing"
    assert not (tmp_path / "t").exists()  # a refusal creates no trial directory


def test_on_plans_the_launcher_as_cli_path_with_a_fresh_trial(tmp_path: Path) -> None:
    launcher, target = _files(tmp_path)
    s = JobLauncherSetting.parse("on", launcher)
    a = plan_launch(s, target_cli=target, trial_root=tmp_path / "t", platform="win32")
    b = plan_launch(s, target_cli=target, trial_root=tmp_path / "t", platform="win32")
    assert isinstance(a, LaunchPlan) and isinstance(b, LaunchPlan)
    assert a.cli_path == str(launcher)
    assert a.target == str(target)
    assert a.trial_dir.is_dir() and a.trial_dir != b.trial_dir
    assert a.nonce != b.nonce and len(a.nonce) == 32
    env = a.launcher_env()
    assert env == {
        "M9H_DIR": str(a.trial_dir),
        "M9H_NONCE": a.nonce,
        "M9H_TARGET": str(target),
        "M9H_ACK_TIMEOUT_MS": "10000",
    }


def test_merge_env_drops_test_only_and_stale_launcher_entries(tmp_path: Path) -> None:
    launcher, target = _files(tmp_path)
    s = JobLauncherSetting.parse("on", launcher)
    plan = plan_launch(s, target_cli=target, trial_root=tmp_path / "t", platform="win32")
    assert plan is not None
    base = {
        "PATH": "p",
        "M9H_TEST_FAIL": "job_create",
        "M9H_TEST_FAIL_TERMINATE": "1",
        "M9H_SELFTEST": "1",
        "M9H_TARGET_ARGS": "--x",
        "M9H_NONCE": "stale",
    }
    env = plan.merge_env(base)
    assert env["PATH"] == "p"
    assert not any(k.startswith(("M9H_TEST_", "M9H_SELFTEST")) for k in env)
    assert "M9H_TARGET_ARGS" not in env
    assert env["M9H_NONCE"] == plan.nonce
