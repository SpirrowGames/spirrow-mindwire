"""``mindwire executor-tick`` (ADR-2026-10-09-23 D11 / INV-0; unit 4b)."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from spirrow_mindwire import cli
from spirrow_mindwire.executor_pool import executor_tick_cli


def _config(tmp_path: Path, *, executor: bool) -> Path:
    cfg = tmp_path / "mindwire.toml"
    body = "schema_version = 1\n"
    if executor:
        slots = (tmp_path / "slots").as_posix()
        body += (
            f'[loop]\nslots_root = "{slots}"\n'
            '[executor_local]\nname = "sg-proof-dev-01"\n'
            '[executor_local.projects]\n"spirrow-playproof" = "spirrow-playproof"\n'
        )
    cfg.write_text(body, encoding="utf-8")
    return cfg


def _main(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    return int(exc.value.code or 0)


def test_unconfigured_host_is_a_no_op(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_git(*a: object, **k: object) -> None:
        raise AssertionError("no git may run on an unconfigured host")

    monkeypatch.setattr(executor_tick_cli, "GitVersionSync", _no_git)
    state = tmp_path / "state"
    cfg = _config(tmp_path, executor=False)
    code = _main(["executor-tick", "--config", str(cfg), "--state-dir", str(state)])
    assert code == 0
    assert json.loads(capsys.readouterr().out) == {"status": "not_configured"}
    assert not state.exists()


def test_request_mode_is_refused_without_a_magickit_adapter(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _config(tmp_path, executor=True)
    code = _main(["executor-tick", "--config", str(cfg), "--state-dir", str(tmp_path / "s")])
    assert code == executor_tick_cli.EXIT_REFUSED
    assert "--report-only" in capsys.readouterr().err


def test_request_mode_refusal_sends_no_http_with_the_request_port_present(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 37 advisory 2: with ``HttpRequestPort`` in the build, request mode is still refused
    before any HTTP client is made, so no claim is sent (until 4c-3c lifts the refusal)."""

    def _no_http(*args: object, **kwargs: object) -> None:
        raise AssertionError("no HTTP client expected")

    monkeypatch.setattr(httpx, "Client", _no_http)
    cfg = _config(tmp_path, executor=True)
    code = _main(["executor-tick", "--config", str(cfg), "--state-dir", str(tmp_path / "s")])
    assert code == executor_tick_cli.EXIT_REFUSED
    assert "--report-only" in capsys.readouterr().err


class _FakeSync:
    def __init__(self, code_dir: Path) -> None:
        self.code_dir = code_dir

    def running_version(self) -> str | None:
        return "executor/v1.0.0"

    def latest_tag(self) -> str | None:
        return "executor/v1.0.0"

    def sync_to(self, tag: str) -> None:
        raise AssertionError("no switch expected")


def test_report_only_prints_the_full_report(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(executor_tick_cli, "GitVersionSync", _FakeSync)
    monkeypatch.setattr(executor_tick_cli, "slot_check", lambda p: None)
    (tmp_path / "slots" / "spirrow-playproof" / "slot-01").mkdir(parents=True)
    state = tmp_path / "state"
    state.mkdir()
    cfg = _config(tmp_path, executor=True)
    code = _main(
        [
            "executor-tick",
            "--config",
            str(cfg),
            "--state-dir",
            str(state),
            "--code-dir",
            str(tmp_path),
            "--report-only",
        ]
    )
    assert code == 0
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
    report = lines[0]["report"]
    assert report["name"] == "sg-proof-dev-01" and report["version"] == "executor/v1.0.0"
    assert report["projects"][0]["free_clean"] == 1
    assert report["projects"][0]["clone_dirty"] is False
    assert lines[-1]["status"] == "idle"


def _two_project_config(tmp_path: Path, *, magickit_url: str | None) -> Path:
    cfg = tmp_path / "mindwire.toml"
    slots = (tmp_path / "slots").as_posix()
    url = f'magickit_url = "{magickit_url}"\n' if magickit_url else ""
    cfg.write_text(
        "schema_version = 1\n"
        f'[loop]\nslots_root = "{slots}"\n'
        f'[executor_local]\nname = "sg-proof-dev-01"\n{url}'
        "[executor_local.projects]\n"
        '"spirrow-playproof" = "spirrow-playproof"\n"spirrow-voxelworld" = "spirrow-voxelworld"\n',
        encoding="utf-8",
    )
    for repo in ("spirrow-playproof", "spirrow-voxelworld"):
        (tmp_path / "slots" / repo / "slot-01").mkdir(parents=True)
    return cfg


def _report_only(tmp_path: Path, cfg: Path) -> int:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    return _main(
        [
            "executor-tick",
            "--config",
            str(cfg),
            "--state-dir",
            str(state),
            "--code-dir",
            str(tmp_path),
            "--report-only",
        ]
    )


def test_report_only_prints_two_projects_without_a_magickit_url(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """INV-0 (Obj-4-1): no Magickit URL keeps the unit-4b stdout report, whatever the count."""
    monkeypatch.setattr(executor_tick_cli, "GitVersionSync", _FakeSync)
    monkeypatch.setattr(executor_tick_cli, "slot_check", lambda p: None)
    code = _report_only(tmp_path, _two_project_config(tmp_path, magickit_url=None))
    assert code == 0
    lines = [json.loads(ln) for ln in capsys.readouterr().out.splitlines()]
    assert [p["project"] for p in lines[0]["report"]["projects"]] == [
        "spirrow-playproof",
        "spirrow-voxelworld",
    ]
    assert lines[-1]["status"] == "idle"


def test_magickit_url_with_two_projects_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(executor_tick_cli, "GitVersionSync", _FakeSync)
    monkeypatch.setattr(executor_tick_cli, "slot_check", lambda p: None)

    def _no_http(*a: object, **k: object) -> None:
        raise AssertionError("nothing may be sent for a two-project report")

    monkeypatch.setattr("httpx.Client.put", _no_http)
    code = _report_only(tmp_path, _two_project_config(tmp_path, magickit_url="http://mk:8000"))
    assert code == 0
    captured = capsys.readouterr()
    assert json.loads(captured.out.splitlines()[-1])["status"] == "report_failed"
    assert "exactly one project" in captured.err
