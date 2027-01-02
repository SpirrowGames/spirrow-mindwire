"""``mindwire executor-recover`` (ADR-2026-10-09-23 4c-3b; thread msg-12681 §3a / INV-0)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from spirrow_mindwire import cli
from spirrow_mindwire.executor_pool import executor_recover_cli


def _config(tmp_path: Path, *, recover: bool) -> Path:
    cfg = tmp_path / "mindwire.toml"
    body = "schema_version = 1\n"
    if recover:
        body += "[executor_pool]\nexecutor_recover = true\n"
    cfg.write_text(body, encoding="utf-8")
    return cfg


def _main(argv: list[str]) -> int:
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    return int(exc.value.code or 0)


def test_off_is_a_no_op_that_reads_no_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_read(*a: object, **k: object) -> None:
        raise AssertionError("no state may be read when executor_recover is off")

    monkeypatch.setattr(executor_recover_cli, "stop_verdict", _no_read)
    cfg = _config(tmp_path, recover=False)
    code = _main(["executor-recover", "--config", str(cfg), "--state-dir", str(tmp_path / "s")])
    assert code == 0
    assert json.loads(capsys.readouterr().out) == {"status": "not_configured"}


def test_on_with_no_inflight_file_stops_marker_absent(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _config(tmp_path, recover=True)
    state = tmp_path / "s"
    state.mkdir()
    code = _main(["executor-recover", "--config", str(cfg), "--state-dir", str(state)])
    assert code == 10
    assert capsys.readouterr().out.strip() == "stop-reason=marker-absent"


def test_on_with_empty_ledgers_exits_zero(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _config(tmp_path, recover=True)
    state = tmp_path / "s"
    state.mkdir()
    (state / "conductor-inflight.json").write_text("{}", encoding="utf-8")
    code = _main(["executor-recover", "--config", str(cfg), "--state-dir", str(state)])
    assert code == 0
    assert capsys.readouterr().out == ""


def test_on_with_a_row_stops_inflight_row(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    cfg = _config(tmp_path, recover=True)
    state = tmp_path / "s"
    state.mkdir()
    (state / "conductor-inflight.json").write_text(
        json.dumps({"run-1": {"project": "spirrow-playproof"}}), encoding="utf-8"
    )
    code = _main(["executor-recover", "--config", str(cfg), "--state-dir", str(state)])
    assert code == 10
    assert capsys.readouterr().out.strip() == (
        "stop-reason=inflight-row executor=local run_id=run-1"
    )


class _DoneClient:
    def __init__(self) -> None:
        self.asked: list[str] = []

    async def status(self, request_id: str) -> object:
        from spirrow_mindwire.executor_pool.remote import RequestRow

        self.asked.append(request_id)
        return RequestRow(request_id, "completed", state="done", completion_auth="token")


def _remote_state(tmp_path: Path) -> Path:
    from spirrow_mindwire.executor_pool.remote_dispatch_ledger import (
        RemoteDispatch,
        RemoteDispatchLedger,
    )

    state = tmp_path / "s"
    state.mkdir()
    RemoteDispatchLedger(state).add(RemoteDispatch("run-1", "sg-proof-dev-01", "T-x", "req-1", "p"))
    (state / "conductor-inflight.json").write_text(
        json.dumps(
            {
                "run-1": {
                    "project": "p",
                    "key": "p/T-x",
                    "executor": "sg-proof-dev-01",
                    "transport": "remote",
                }
            }
        ),
        encoding="utf-8",
    )
    return state


def test_on_recovers_a_completed_remote_run_then_exits_zero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    client = _DoneClient()
    seen: list[str] = []

    def _factory(url: str) -> _DoneClient:
        seen.append(url)
        return client

    monkeypatch.setattr(executor_recover_cli, "_client_for", _factory)
    cfg = _config(tmp_path, recover=True)
    cfg.write_text(
        cfg.read_text(encoding="utf-8") + 'magickit_url = "http://magickit.invalid:8000"\n',
        encoding="utf-8",
    )
    state = _remote_state(tmp_path)
    code = _main(["executor-recover", "--config", str(cfg), "--state-dir", str(state)])
    assert code == 0
    assert capsys.readouterr().out == ""
    assert seen == ["http://magickit.invalid:8000"]
    assert client.asked == ["req-1"]


def test_on_without_magickit_url_runs_no_recovery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def _no_client(url: str) -> None:
        raise AssertionError("no Magickit client without magickit_url")

    monkeypatch.setattr(executor_recover_cli, "_client_for", _no_client)
    cfg = _config(tmp_path, recover=True)
    state = _remote_state(tmp_path)
    code = _main(["executor-recover", "--config", str(cfg), "--state-dir", str(state)])
    assert code == 10
    assert capsys.readouterr().out.strip() == (
        "stop-reason=inflight-row executor=sg-proof-dev-01 run_id=run-1"
    )
