"""T-unified-stop-watchdog: the open stops go to the Operator board (``PUT /v1/stops/{host}``).

The contract is fixed with magickit's receiver (same thread). The board turns red when puts stop
arriving for ``stale_after_seconds``, which is how a whole-host outage becomes visible.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from spirrow_mindwire.stall_ledger import board
from spirrow_mindwire.stall_ledger.notify import OpenStop

NOW = datetime(2026, 11, 30, 7, 0, tzinfo=UTC)


def _stop() -> OpenStop:
    return OpenStop(
        notice_id="thread:p/T-a@x",
        unit="thread:p/T-a",
        since=NOW - timedelta(hours=7),
        next_token="Bohr",
        reason="理由不明",
    )


def test_payload_matches_the_receiver_contract() -> None:
    body = board.payload(
        [_stop()], {"chatroom:p": ("http_error", NOW - timedelta(hours=2))}, now=NOW
    )
    assert body == {
        "schema": 1,
        "generated_at": "2026-11-30T07:00:00Z",
        "stale_after_seconds": 2700,
        "stops": [
            {
                "unit": "thread:p/T-a",
                "since": "2026-11-30T00:00:00Z",
                "next": "Bohr",
                "reason": "理由不明",
                "next_action": "不明",
            }
        ],
        "blind": [
            {
                "source": "chatroom:p",
                "outcome": "http_error",
                "since": "2026-11-30T05:00:00Z",
                "next_action": "tomtebo の直接セッション: magickit (MCP) が応答しているか確かめる",
            }
        ],
    }


def test_stale_after_is_three_ledger_ticks() -> None:
    assert timedelta(minutes=45) == board.STALE_AFTER


def test_url_quotes_the_host() -> None:
    assert board.url_for("https://h/", "sg-tomtebo-01") == "https://h/v1/stops/sg-tomtebo-01"
    assert board.url_for("https://h", "a b") == "https://h/v1/stops/a%20b"


def test_push_without_a_base_url_is_a_failure_not_a_skip() -> None:
    result = board.push(base_url="", host="h", stops=[], blind={}, now=NOW)
    assert not result.ok and board.ENV_BASE_URL in result.detail


def test_push_puts_once_to_the_host_url() -> None:
    calls: list[tuple[str, dict[str, Any]]] = []

    def putter(url: str, body: dict[str, Any]) -> board.PutResult:
        calls.append((url, body))
        return board.PutResult(True, "http_200")

    result = board.push(
        base_url="https://dash", host="h", stops=[_stop()], blind={}, now=NOW, putter=putter
    )
    assert result.ok
    ((url, body),) = calls
    assert url == "https://dash/v1/stops/h"
    assert [s["unit"] for s in body["stops"]] == ["thread:p/T-a"]


def test_an_empty_set_is_still_put() -> None:
    """No stops is news too: the put clears the board and keeps its clock fresh."""
    calls: list[dict[str, Any]] = []

    def putter(_url: str, body: dict[str, Any]) -> board.PutResult:
        calls.append(body)
        return board.PutResult(True, "http_200")

    board.push(base_url="https://dash", host="h", stops=[], blind={}, now=NOW, putter=putter)
    assert calls and calls[0]["stops"] == []


def test_partial_reads_count_as_a_blind_source() -> None:
    """2026-11-30 07:42: a repository listed 5 open PRs and read none of them. The heartbeat said
    ``ok``; only ``unrecognized`` showed it. It must reach the blind-source notice."""
    import importlib.util
    import sys
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "stall_ledger_tick.py"
    spec = importlib.util.spec_from_file_location("_usw_tick", path)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cli
    spec.loader.exec_module(cli)
    beat = {
        "kind": "heartbeat",
        "evaluated": True,
        "sources": [
            {"name": "github:o/r", "fetch_outcome": "ok", "examined": 5, "unrecognized": 5},
            {"name": "chatroom:p", "fetch_outcome": "ok", "examined": 9, "unrecognized": 0},
            {"name": "github:o/s", "fetch_outcome": "timeout", "examined": 0, "unrecognized": 0},
        ],
    }
    assert cli._failing_sources([beat], None) == {
        "github:o/r": "partial: 5 of 5 unreadable",
        "github:o/s": "timeout",
    }
