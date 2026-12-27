"""PR-G: attempt control wired into the composer CLI (rev.4 (a), rev.5 O-1/O-2/O-4)."""

from __future__ import annotations

import dataclasses
import json
from io import StringIO
from pathlib import Path

import pytest

from spirrow_mindwire.decision_request import cli
from spirrow_mindwire.decision_request.attempt_session import CardEffect, ReferBackEffect
from spirrow_mindwire.decision_request.cli import _attempt_outcome, main
from spirrow_mindwire.decision_request.recovery_contract import ComposeFailedDetail
from spirrow_mindwire.decision_request.refer_back_tick import DB_FILENAME
from spirrow_mindwire.decision_request.value_objects import ComposerStatus, DecisionRequestEnvelope

PAYLOAD = {
    "schema_version": 1,
    "project": "p",
    "thread_id": "T-1",
    "last_msg_id": "msg-9",
    "stop_reason": "human",
    "rounds": 1,
    "thread_title": "t",
    "tail_requested": 5,
    "total_messages": 1,
    "tail": [{"msg_id": "msg-9", "author": "Bohr", "body": "x"}],
}


def _run(monkeypatch: pytest.MonkeyPatch, state: Path, backend: str, *extra: str) -> int:
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(PAYLOAD)))
    return main(
        [
            "--backend",
            backend,
            "--prompt-version",
            "5",
            "--state-dir",
            str(state),
            "--attempt-deadline-seconds",
            "240",
            *extra,
        ]
    )


def _count(state: Path, table: str) -> int:
    import sqlite3

    conn = sqlite3.connect(state / DB_FILENAME)
    try:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
    finally:
        conn.close()


def test_state_dir_needs_deadline_and_v5(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for argv in (
        ["--state-dir", str(tmp_path), "--prompt-version", "5"],
        ["--state-dir", str(tmp_path), "--attempt-deadline-seconds", "240"],
    ):
        monkeypatch.setattr("sys.stdin", StringIO(json.dumps(PAYLOAD)))
        with pytest.raises(SystemExit) as exc:
            main(argv)
        assert exc.value.code == 2
    assert not (tmp_path / DB_FILENAME).exists()


def test_card_is_output_then_replayed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert _run(monkeypatch, tmp_path, "stub") == 0
    first = capsys.readouterr().out.strip()
    assert json.loads(first)["composer_status"] == "ok"
    # A second run on the same key replays without composing (O-2).
    monkeypatch.setattr(cli, "_compose_envelope", _boom)
    assert _run(monkeypatch, tmp_path, "stub") == 0
    assert capsys.readouterr().out.strip() == first


def _boom(*_a: object, **_k: object) -> object:
    raise AssertionError("composer must not be called")


def test_three_failures_then_compose_failed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    assert _run(monkeypatch, tmp_path, "fail-error") == 3
    assert capsys.readouterr().out == ""
    assert _run(monkeypatch, tmp_path, "fail-error") == 3
    assert capsys.readouterr().out == ""
    # The third failure reaches COMPOSE_FAILED in the same run (Obj-38-7).
    assert _run(monkeypatch, tmp_path, "fail-error") == 0
    assert json.loads(capsys.readouterr().out)["composer_status"] == "error"
    assert _count(tmp_path, "recovery_records") == 1
    # A 4th run composes nothing and writes no second record.
    monkeypatch.setattr(cli, "_compose_envelope", _boom)
    assert _run(monkeypatch, tmp_path, "fail-error") == 0
    assert _count(tmp_path, "recovery_records") == 1
    assert _count(tmp_path, "reservations") == 0


def test_refer_back_creates_one_reservation(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    real = cli._compose_envelope

    def referred(args: object, request: object) -> object:
        env = real(args, request)  # type: ignore[arg-type]
        return dataclasses.replace(
            env,
            composer_status=ComposerStatus.REFERRED,
            error="referred",
            output=None,
            extras={
                **env.extras,
                "composer_route": "refer_back",
                "refer_back_kind": "means_only",
                "refer_back_reason": "r",
            },
        )

    monkeypatch.setattr(cli, "_compose_envelope", referred)
    assert _run(monkeypatch, tmp_path, "stub") == 0
    first = capsys.readouterr().out.strip()
    assert json.loads(first)["composer_status"] == "referred"
    assert _run(monkeypatch, tmp_path, "stub") == 0
    assert capsys.readouterr().out.strip() == first
    assert _count(tmp_path, "reservations") == 1
    assert _count(tmp_path, "refer_back_bodies") == 1


def test_outcome_mapping(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(PAYLOAD)))
    main(["--backend", "stub"])
    env = DecisionRequestEnvelope.from_json(json.loads(capsys.readouterr().out))
    key = ("p", "T-1", "msg-9")
    assert _attempt_outcome(env, key, "r1") == (None, CardEffect())
    err = dataclasses.replace(env, composer_status=ComposerStatus.ERROR, output=None, error="e")
    assert _attempt_outcome(err, key, "r1") == (ComposeFailedDetail.VALIDATION, None)
    tmo = dataclasses.replace(env, composer_status=ComposerStatus.TIMEOUT, output=None, error="t")
    assert _attempt_outcome(tmo, key, "r1") == (ComposeFailedDetail.TIMEOUT, None)
    ref = dataclasses.replace(
        env,
        composer_status=ComposerStatus.REFERRED,
        error="referred",
        output=None,
        extras={"composer_route": "refer_back", "refer_back_kind": "means_only"},
    )
    detail, effect = _attempt_outcome(ref, key, "r1")
    assert detail is None and isinstance(effect, ReferBackEffect)
    assert effect.reservation.origin_head == "msg-9"
