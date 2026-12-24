from __future__ import annotations

import logging
from typing import Any

import pytest

from spirrow_mindwire.claude_code.tools.relay_server import (
    RELAY_TOOL,
    RelayCallError,
    RelayTool,
    RelayTurn,
    build_relay_mcp_server,
    build_relay_tools,
)
from spirrow_mindwire.config import TurnConfig
from spirrow_mindwire.relay.core import RELAY_FAILED_TEXT

TURN = RelayTurn("spirrow-mindwire", "T-origin", "msg-1", "Bohr")
SECRET = "google:relay-bot@example.com tok_ABCDEF123456"


def _text(result: dict[str, Any]) -> str:
    text = result["content"][0]["text"]
    assert isinstance(text, str)
    return text


def test_relay_flag_defaults_off() -> None:
    cfg = TurnConfig()
    assert cfg.relay.enabled is False
    assert cfg.relay.personas == ("Bohr",)


async def _never(turn: RelayTurn, target: str, body: str) -> dict[str, Any]:
    raise AssertionError("transport must not be reached")


def test_server_not_built_when_off_or_other_persona() -> None:
    assert build_relay_mcp_server(enabled=False, personas=("Bohr",), turn=TURN, post=_never) is None
    other = RelayTurn("spirrow-mindwire", "T-origin", "msg-1", "Heisenberg")
    assert build_relay_mcp_server(enabled=True, personas=("Bohr",), turn=other, post=_never) is None
    assert build_relay_mcp_server(enabled=True, personas=("Bohr",), turn=TURN, post=_never)


@pytest.mark.anyio
async def test_role_supplies_only_target_and_body() -> None:
    seen: list[tuple[RelayTurn, str, str]] = []

    async def post(turn: RelayTurn, target: str, body: str) -> dict[str, Any]:
        seen.append((turn, target, body))
        return {"msg_id": "msg-9"}

    (t,) = build_relay_tools(RelayTool(TURN, post))
    assert t.name == RELAY_TOOL
    assert isinstance(t.input_schema, dict)
    assert set(t.input_schema) == {"target", "body"}
    result = await t.handler(
        {"target": "spirrow-docs/T-x", "body": "hello", "origin_thread": "T-evil", "head": "msg-0"}
    )
    assert "is_error" not in result
    assert seen == [(TURN, "spirrow-docs/T-x", "hello")]


@pytest.mark.anyio
async def test_server_details_never_reach_the_role(caplog: pytest.LogCaptureFixture) -> None:
    async def known(turn: RelayTurn, target: str, body: str) -> dict[str, Any]:
        raise RelayCallError("RelayTargetNotReferenced", SECRET, {"principal": SECRET})

    async def unknown(turn: RelayTurn, target: str, body: str) -> dict[str, Any]:
        raise RelayCallError("Weird", SECRET, {"principal": SECRET})

    async def crash(turn: RelayTurn, target: str, body: str) -> dict[str, Any]:
        raise RuntimeError(SECRET)

    caplog.set_level(logging.WARNING)
    for post in (known, unknown, crash):
        result = await RelayTool(TURN, post).call({"target": "T-x", "body": "b"})
        assert result["is_error"] is True
        assert "relay-bot" not in _text(result) and "tok_" not in _text(result)
    assert _text(await RelayTool(TURN, unknown).call({"target": "T-x", "body": "b"})) == (
        RELAY_FAILED_TEXT
    )
    assert "relay-bot@example.com" not in caplog.text


@pytest.mark.anyio
async def test_guard_applies_before_transport() -> None:
    calls = 0

    async def post(turn: RelayTurn, target: str, body: str) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {}

    relay = RelayTool(TURN, post)
    assert (await relay.call({"target": "T-x", "body": "ok\nNEXT: Einstein"}))["is_error"]
    for _ in range(3):
        assert "is_error" not in await relay.call({"target": "T-x", "body": "ok"})
    assert (await relay.call({"target": "T-y", "body": "ok"}))["is_error"]
    assert calls == 3
