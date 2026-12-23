"""PR-4 D4-3: the B-7 usage sender (Bohr msg-13225 / msg-13228, Einstein rounds 10-11)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import precedent_usages as pu

HASH = "pv1:" + "c" * 64


def _row(msg_id: str, pid: str = "p-1", version: int | None = 1, **kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "kind": "decided",
        "ts": "2026-12-23T00:00:00Z",
        "project": "spirrow-mindwire",
        "thread": "T-x",
        "msg_id": msg_id,
        "author": "Heisenberg",
        "author_role": "implementer",
        "what": "w",
        "reason": f"r PRECEDENT: {pid}@v{version}",
        "precedent_citation": f"{pid}@v{version}",
        "precedent_id": pid,
        "precedent_version": version,
        "precedents_hash": HASH,
    }
    row.update(kw)
    return row


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


class _Server:
    """A B-7 receiver: keyed, ``replayed`` on the same record, scripted statuses per msg_id."""

    def __init__(self) -> None:
        self.rows: dict[tuple[Any, ...], Mapping[str, Any]] = {}
        self.calls: list[Mapping[str, Any]] = []
        self.script: dict[str, int | Exception] = {}

    def post(self, body: Mapping[str, Any]) -> tuple[int, Any]:
        self.calls.append(dict(body))
        scripted = self.script.get(body["msg_id"])
        if isinstance(scripted, Exception):
            raise scripted
        if scripted is not None:
            return scripted, None
        key = tuple(body[k] for k in ("project", "thread_id", "msg_id", "precedent_id", "version"))
        if key in self.rows:
            return (200, {"replayed": True}) if self.rows[key] == body else (409, None)
        self.rows[key] = dict(body)
        return 201, {"replayed": False}


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "tier_c_decisions_log.jsonl", tmp_path / pu.CURSOR_FILENAME


def test_record_uses_b7_fields_and_the_cited_version(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1", version=2)])
    server = _Server()
    report = pu.send_pending(log, cursor, server.post)
    assert report.sent == 1
    assert server.calls == [
        {
            "project": "spirrow-mindwire",
            "thread_id": "T-x",
            "msg_id": "msg-1",
            "author": "Heisenberg",
            "precedent_id": "p-1",
            "version": 2,
            "precedents_hash": HASH,
        }
    ]


def test_resend_is_replayed_and_counted_once(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1")])
    server = _Server()
    pu.send_pending(log, cursor, server.post)
    cursor.unlink()  # a stop after magickit's accept but before the cursor was saved
    report = pu.send_pending(log, cursor, server.post)
    assert (report.sent, report.replayed) == (0, 1)
    assert len(server.rows) == 1


def test_transport_failure_leaves_the_cursor(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1"), _row("msg-2")])
    server = _Server()
    server.script["msg-1"] = pu.UsageTransportError("timed out")
    report = pu.send_pending(log, cursor, server.post)
    assert report.stopped is not None and "timed out" in report.stopped
    assert pu.read_cursor(cursor) == 0
    del server.script["msg-1"]
    assert pu.send_pending(log, cursor, server.post).sent == 2


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_non_record_failures_leave_the_cursor(paths: tuple[Path, Path], status: int) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1"), _row("msg-2")])
    server = _Server()
    server.script["msg-1"] = status
    report = pu.send_pending(log, cursor, server.post)
    assert report.stopped == f"HTTP {status}"
    assert pu.read_cursor(cursor) == 0
    assert [c["msg_id"] for c in server.calls] == ["msg-1"]


@pytest.mark.parametrize("status", [400, 409])
def test_record_rejection_skips_only_that_record(paths: tuple[Path, Path], status: int) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1"), _row("msg-2")])
    server = _Server()
    server.script["msg-1"] = status
    report = pu.send_pending(log, cursor, server.post)
    assert (report.rejected, report.sent, report.stopped) == (1, 1, None)
    assert pu.read_cursor(cursor) == log.stat().st_size
    assert pu.send_pending(log, cursor, server.post).rejected == 0  # not retried


def test_unsendable_and_unrelated_rows_are_passed_over(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(
        log,
        [
            {"kind": "decided", "author_role": "proposer", "msg_id": "msg-0"},  # no citation
            _row("msg-1", version=None),  # no version: B-7 has no key for it
            _row("msg-2", project=None),  # written before rows carried a project
            _row("msg-3", author_role="naysayer"),  # a violation, not a usage
            _row("msg-4"),
        ],
    )
    server = _Server()
    report = pu.send_pending(log, cursor, server.post)
    assert [c["msg_id"] for c in server.calls] == ["msg-4"]
    assert report.unsendable == 2


def test_partial_last_line_waits(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1")])
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_row("msg-2"))[:20])
    server = _Server()
    pu.send_pending(log, cursor, server.post)
    assert [c["msg_id"] for c in server.calls] == ["msg-1"]
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_row("msg-2"))[20:] + "\n")
    pu.send_pending(log, cursor, server.post)
    assert [c["msg_id"] for c in server.calls] == ["msg-1", "msg-2"]


def test_cursor_past_the_end_restarts_and_replays(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1")])
    server = _Server()
    pu.send_pending(log, cursor, server.post)
    pu.write_cursor(cursor, 10_000)
    report = pu.send_pending(log, cursor, server.post)
    assert report.replayed == 1


def test_batch_limit(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row(f"msg-{i}") for i in range(5)])
    server = _Server()
    report = pu.send_pending(log, cursor, server.post, max_records=2)
    assert (report.sent, report.stopped) == (2, "batch limit")
    assert pu.send_pending(log, cursor, server.post, max_records=10).sent == 3
