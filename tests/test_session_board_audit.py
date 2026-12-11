"""``mindwire session-board-audit`` (T-session-board-rows-leak-without-host-crash v2 D-3)."""

from __future__ import annotations

import argparse
import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import session_board_audit as audit_mod
from spirrow_mindwire.conductor.session_board import (
    HOLDER_LOCAL_ALIVE,
    HOLDER_LOCAL_DEAD,
    HOLDER_UNKNOWN,
    TOOL_LIST,
)
from spirrow_mindwire.conductor.session_claim_store import ClaimRecord
from spirrow_mindwire.session_board_audit import AUDIT_PREFIX, audit, select_stale_rows

_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
_THRESHOLD = 3600.0


def _row(uuid: str, age_s: float, **kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "cc_session_uuid": uuid,
        "thread_id": f"T-{uuid}",
        "identity": "Heisenberg",
        "source": "loop",
        "ended_at": None,
        "started_at": (_NOW - timedelta(seconds=age_s)).isoformat().replace("+00:00", "Z"),
    }
    row.update(kw)
    return row


def test_threshold_boundary() -> None:
    items = [_row("just-before", _THRESHOLD - 1), _row("at", _THRESHOLD), _row("after", 9999)]
    kept = select_stale_rows(items, now=_NOW, threshold_s=_THRESHOLD)
    assert [r["cc_session_uuid"] for r in kept] == ["at", "after"]


def test_ended_and_non_loop_rows_are_excluded() -> None:
    items = [
        _row("ended", 9999, ended_at="2026-12-11T00:00:00Z"),
        _row("hook", 9999, source="hook"),
        _row("open", 9999),
    ]
    kept = select_stale_rows(items, now=_NOW, threshold_s=_THRESHOLD)
    assert [r["cc_session_uuid"] for r in kept] == ["open"]


def test_unreadable_started_at_is_kept() -> None:
    kept = select_stale_rows(
        [_row("bad", 0, started_at="not a time")], now=_NOW, threshold_s=_THRESHOLD
    )
    assert [r["cc_session_uuid"] for r in kept] == ["bad"]


class _Mcp:
    def __init__(self, by_project: dict[str, Any]) -> None:
        self.by_project = by_project
        self.calls: list[dict[str, Any]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        assert name == TOOL_LIST
        self.calls.append(arguments)
        answer = self.by_project[arguments["project"]]
        if isinstance(answer, Exception):
            raise answer
        return answer


def _record(uuid: str, *, hostname: str, pid: int | None) -> ClaimRecord:
    return ClaimRecord(
        cc_session_uuid=uuid,
        project="p",
        thread_id="T",
        identity="Heisenberg",
        mindwire_session_id="tok-secret",
        hostname=hostname,
        conductor_pid=pid,
        conductor_create_time=1.0,
        host_boot_time=None,
        turn_id=None,
        repo_dir=None,
        created_at="2026-12-11T00:00:00Z",
    )


def _audit(mcp: _Mcp, projects: list[str], records: dict[str, ClaimRecord]) -> dict[str, Any]:
    def load(uuid: str) -> ClaimRecord | None:
        if uuid == "boom":
            raise OSError("unreadable record")
        return records.get(uuid)

    return asyncio.run(
        audit(
            mcp,
            projects,
            now=_NOW,
            threshold_s=_THRESHOLD,
            load_record=load,
            here="host-a",
            alive=lambda pid, ct: pid == 1,
        )
    )


def test_project_read_failure_is_reported_and_others_continue() -> None:
    mcp = _Mcp(
        {
            "a": RuntimeError("down, args echo tok-secret"),
            "b": {"status": "listed", "items": [_row("u1", 9999)]},
            "c": {"status": "error"},
        }
    )
    out = _audit(mcp, ["a", "b", "c"], {})
    assert [u["project"] for u in out["unreadable"]] == ["a", "c"]
    assert out["unreadable"][0]["detail"] == "list raised RuntimeError"
    assert [(r["project"], r["uuid"]) for r in out["rows"]] == [("b", "u1")]
    assert "tok-secret" not in json.dumps(out)


def test_rows_are_classed_from_this_hosts_records() -> None:
    items = [_row(u, 9999) for u in ("alive", "dead", "other-host", "none", "boom")]
    mcp = _Mcp({"p": {"status": "listed", "items": items}})
    records = {
        "alive": _record("alive", hostname="host-a", pid=1),
        "dead": _record("dead", hostname="host-a", pid=2),
        "other-host": _record("other-host", hostname="host-b", pid=1),
    }
    out = _audit(mcp, ["p"], records)
    assert {r["uuid"]: r["class"] for r in out["rows"]} == {
        "alive": HOLDER_LOCAL_ALIVE,
        "dead": HOLDER_LOCAL_DEAD,
        "other-host": HOLDER_UNKNOWN,
        "none": HOLDER_UNKNOWN,
        "boom": HOLDER_UNKNOWN,
    }
    assert "tok-secret" not in json.dumps(out)
    assert mcp.calls == [{"project": "p"}]


def test_cli_prints_one_prefixed_line(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    from spirrow_mindwire import cli
    from spirrow_mindwire.magickit import client as client_mod

    mcp = _Mcp({"p": {"status": "listed", "items": [_row("u1", 10 * 86400)]}})
    monkeypatch.setattr(client_mod, "StreamableHttpChatroomMcp", lambda: mcp)
    monkeypatch.setattr(
        "sys.argv",
        ["mindwire", "session-board-audit", "--project", "p", "--config", str(tmp_path / "x")],
    )
    with pytest.raises(SystemExit) as exc:
        cli.main()
    assert exc.value.code == 0
    lines = [ln for ln in capsys.readouterr().out.splitlines() if ln.startswith(AUDIT_PREFIX)]
    assert len(lines) == 1
    row = json.loads(lines[0][len(AUDIT_PREFIX) :])
    assert [r["uuid"] for r in row["rows"]] == ["u1"]
    assert row["threshold_s"] > audit_mod.GRACE_S


def test_run_reports_failure_as_exit_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    async def _boom(*a: Any, **k: Any) -> dict[str, Any]:
        raise RuntimeError("unexpected")

    monkeypatch.setattr(audit_mod, "audit", _boom)
    from spirrow_mindwire.magickit import client as client_mod

    monkeypatch.setattr(client_mod, "StreamableHttpChatroomMcp", lambda: object())
    ns = argparse.Namespace(project=["p"], state_dir=None, config=tmp_path / "x")
    assert audit_mod.run(ns) == 1
    assert AUDIT_PREFIX not in capsys.readouterr().out
