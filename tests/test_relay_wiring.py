"""Design W wiring (msg-13726 Obj-1): config → proposer adapter → relay tool → Magickit transport.

The relay tool reaches a session only when ``[turn.relay] enabled`` is on, the spawned persona is
listed, and the daemon's Magickit connection is given. The head is the delivered message, and
the transport is ``chatroom_relay_post`` on that existing connection (design v0.12, msg-13933).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from test_claude_code_sdk_adapter import _event, _FakeClient, _thread_ref

from spirrow_mindwire.adapters.claude_code_sdk import ClaudeCodeSdkAdapter, _PathScopeGuard
from spirrow_mindwire.claude_code.tools.relay_server import (
    RELAY_ALLOWED_TOOLS,
    RELAY_SERVER_NAME,
    RelayCallError,
    RelayTurn,
    mcp_relay_post,
)
from spirrow_mindwire.config import TurnRelayConfig
from spirrow_mindwire.loop_runner import build_proposer
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.ports import SpawnContext
from spirrow_mindwire.relay.core import role_error_text
from spirrow_mindwire.value_objects import Role, SessionState


class _Mcp:
    def __init__(self, *, error: Exception | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error = error

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.error is not None:
            raise self.error
        return {"msg_id": "msg-77"}


def _ctx(persona: str) -> SpawnContext:
    async def on_reply(_draft: Any) -> None:
        return None

    async def on_event_log(_event: Any) -> None:
        return None

    return SpawnContext(
        on_reply=on_reply,
        on_event_log=on_event_log,
        own_role=Role.PROPOSER,
        own_instance_id=persona,
    )


async def _spawn(
    tmp_path: Path, *, relay: TurnRelayConfig | None, mcp: _Mcp | None, persona: str = "Bohr"
) -> tuple[ClaudeCodeSdkAdapter, Any, list[Any]]:
    seen: list[Any] = []
    client = _FakeClient([])

    def factory(options: Any) -> _FakeClient:
        seen.append(options)
        return client

    adapter = ClaudeCodeSdkAdapter(cwd=tmp_path, client_factory=factory, relay=relay, relay_mcp=mcp)
    handle = await adapter.spawn(_thread_ref(), Role.PROPOSER, _ctx(persona))
    return adapter, handle, seen


@pytest.mark.anyio
async def test_spawn_attaches_relay_only_when_enabled_for_persona(tmp_path: Path) -> None:
    on = TurnRelayConfig(enabled=True)
    _, _, seen = await _spawn(tmp_path, relay=on, mcp=_Mcp())
    (options,) = seen
    assert RELAY_SERVER_NAME in options.mcp_servers
    assert set(RELAY_ALLOWED_TOOLS) <= set(options.allowed_tools)
    for relay, mcp, persona in (
        (TurnRelayConfig(), _Mcp(), "Bohr"),  # default: off
        (on, _Mcp(), "Heisenberg"),  # persona not listed
        (on, None, "Bohr"),  # no Magickit connection
        (None, _Mcp(), "Bohr"),
    ):
        _, _, seen = await _spawn(tmp_path, relay=relay, mcp=mcp, persona=persona)
        (options,) = seen
        assert RELAY_SERVER_NAME not in options.mcp_servers
        assert not set(RELAY_ALLOWED_TOOLS) & set(options.allowed_tools)


@pytest.mark.anyio
async def test_delivered_message_is_the_head_and_resets_the_guard(tmp_path: Path) -> None:
    mcp = _Mcp()
    adapter, handle, _ = await _spawn(tmp_path, relay=TurnRelayConfig(enabled=True), mcp=mcp)
    relay = adapter._relay_tools[handle]
    before = await relay.call({"target": "spirrow-docs/T-x", "body": "fyi"})
    assert before["is_error"] is True  # nothing delivered yet: no turn to relay from
    assert before["content"][0]["text"] == role_error_text("RelayStaleHead")
    assert mcp.calls == []

    with pytest.raises(Exception):  # noqa: B017 — the fake client yields no reply; only the head matters
        await adapter.deliver_event(handle, _event(author="Fermi", msg_id="msg-7"))
    for _ in range(3):
        assert "is_error" not in await relay.call({"target": "spirrow-docs/T-x", "body": "fyi"})
    assert (await relay.call({"target": "spirrow-docs/T-x", "body": "fyi"}))["is_error"]
    name, args = mcp.calls[0]
    assert name == "chatroom_relay_post"
    assert args == {
        "origin_project": "spirrow-mindwire",
        "origin_thread": "01JTHREAD",
        "head_msg_id": "msg-7",
        "author": "Bohr",
        "target": "spirrow-docs/T-x",
        "content": "fyi",
    }
    adapter._sessions[handle].state = SessionState.IDLE  # the fake reply failed the session
    with pytest.raises(Exception):  # noqa: B017
        await adapter.deliver_event(handle, _event(author="Fermi", msg_id="msg-8"))
    assert "is_error" not in await relay.call({"target": "spirrow-docs/T-x", "body": "fyi"})
    assert mcp.calls[-1][1]["head_msg_id"] == "msg-8"


@pytest.mark.anyio
async def test_transport_carries_only_the_envelope_error_type() -> None:
    turn = RelayTurn("p", "T-o", "msg-1", "Bohr")
    post = mcp_relay_post(_Mcp(error=MagickitMcpError("secret prose", error_type="RelayDuplicate")))
    with pytest.raises(RelayCallError) as info:
        await post(turn, "T-x", "b")
    assert info.value.error_type == "RelayDuplicate"
    post = mcp_relay_post(_Mcp(error=MagickitMcpError("transport down")))
    with pytest.raises(RelayCallError) as info:
        await post(turn, "T-x", "b")
    assert info.value.error_type is None


def test_build_proposer_admits_relay_tool_only_when_enabled(tmp_path: Path) -> None:
    mcp = _Mcp()
    on = build_proposer(tmp_path, readonly_mcp=mcp, relay=TurnRelayConfig(enabled=True))
    off = build_proposer(tmp_path, readonly_mcp=mcp, relay=TurnRelayConfig())
    none = build_proposer(tmp_path, relay=TurnRelayConfig(enabled=True))
    g_on, g_off, g_none = (a._can_use_tool for a in (on, off, none))
    assert isinstance(g_on, _PathScopeGuard)
    assert isinstance(g_off, _PathScopeGuard)
    assert isinstance(g_none, _PathScopeGuard)
    assert set(RELAY_ALLOWED_TOOLS) <= g_on.mcp_tools
    assert not set(RELAY_ALLOWED_TOOLS) & g_off.mcp_tools
    assert not set(RELAY_ALLOWED_TOOLS) & g_none.mcp_tools
    assert off._relay is None and none._relay is None
