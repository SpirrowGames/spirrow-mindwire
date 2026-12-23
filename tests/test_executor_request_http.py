"""DRAFT tests for request_http (4c-3a unit 1)."""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from spirrow_mindwire.executor_pool.executor_port import TurnResult
from spirrow_mindwire.executor_pool.request_http import HttpRequestPort, RequestPortError

TOKEN = "tok-SECRET-123"


def _port(handler: Callable[[httpx.Request], httpx.Response]) -> HttpRequestPort:
    client = httpx.Client(transport=httpx.MockTransport(handler))
    return HttpRequestPort("http://mk", instance_id="i-1", identity="Heisenberg", client=client)


def test_claim_sends_capability_and_returns_token() -> None:
    seen: dict[str, Any] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["url"] = str(req.url)
        seen["body"] = json.loads(req.content)
        return httpx.Response(
            200, json={"transitioned": True, "turn_request": {}, "claim_token": TOKEN}
        )

    grant = _port(handler).claim("r1", "sg-proof-dev-01")
    assert seen["url"].endswith("/v1/executor-pool/turn-requests/r1/claim")
    assert seen["body"] == {
        "executor": "sg-proof-dev-01",
        "instance_id": "i-1",
        "identity": "Heisenberg",
        "claim_token_capable": True,
    }
    assert grant is not None and grant.claim_token == TOKEN


@pytest.mark.parametrize("status", [409, 422])
def test_refused_complete_and_heartbeat_are_sent_once(status: int) -> None:
    calls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(req.url.path)
        return httpx.Response(
            status, json={"detail": [{"type": "missing", "field": "claim_token"}]}
        )

    port = _port(handler)
    assert port.heartbeat("r1", "e1", TOKEN) is False
    assert (
        port.complete(TurnResult(request_id="r1", ok=True, body="b"), TOKEN, executor="e1") is False
    )
    assert len(calls) == 2


def test_422_log_carries_type_and_field_only(caplog: pytest.LogCaptureFixture) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            422,
            json={"detail": [{"type": "string_type", "field": None, "input": "LEAK"}], "x": "LEAK"},
        )

    with caplog.at_level(logging.WARNING):
        assert _port(handler).heartbeat("r1", "e1", TOKEN) is False
    assert "string_type" in caplog.text
    assert "LEAK" not in caplog.text
    assert TOKEN not in caplog.text


def test_bad_request_id_never_reaches_the_client() -> None:
    def handler(req: httpx.Request) -> httpx.Response:  # pragma: no cover
        raise AssertionError("sent")

    with pytest.raises(RequestPortError):
        _port(handler).claim("a/../b", "e1")
