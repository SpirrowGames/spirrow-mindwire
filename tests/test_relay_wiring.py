"""Design W wiring (msg-13726 Obj-1): config → proposer adapter → relay tool → Magickit transport.

The relay tool reaches a session only when ``[turn.relay] enabled`` is on, the spawned persona is
listed, and the daemon's Magickit connection is given. The head is the delivered message, and
the transport is ``chatroom_relay_post`` on that existing connection (design v0.12, msg-13933).
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams
from test_claude_code_sdk_adapter import _assistant, _event, _FakeClient, _result, _thread_ref

from spirrow_mindwire.adapters.claude_code_sdk import (
    ClaudeCodeSdkAdapter,
    ClaudeCodeSdkDeliveryError,
    _PathScopeGuard,
)
from spirrow_mindwire.claude_code.tools.relay_server import (
    RELAY_ALLOWED_TOOLS,
    RELAY_SERVER_NAME,
    RELAY_TOOL,
    RelayCallError,
    RelayTool,
    RelayTurn,
    mcp_relay_post,
)
from spirrow_mindwire.config import TurnRelayConfig
from spirrow_mindwire.loop_runner import build_proposer
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.ports import SpawnContext
from spirrow_mindwire.relay.core import role_error_text
from spirrow_mindwire.value_objects import Role

_UNSET: Any = object()


class _Mcp:
    def __init__(self, *, error: Exception | None = None, result: Any = _UNSET) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.error = error
        self.result = {"msg_id": "msg-77"} if result is _UNSET else result

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.error is not None:
            raise self.error
        return self.result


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


async def _call_registered(options: Any, target: str = "spirrow-docs/T-x") -> Any:
    """Call ``relay_report`` through the MCP server registered in the spawn options."""
    server = options.mcp_servers[RELAY_SERVER_NAME]["instance"]
    handler = server.request_handlers[CallToolRequest]
    request = CallToolRequest(
        method="tools/call",
        params=CallToolRequestParams(name=RELAY_TOOL, arguments={"target": target, "body": "fyi"}),
    )
    return (await handler(request)).root


class _RelayingClient(_FakeClient):
    """A fake SDK client whose turn calls the registered relay tool ``calls`` times."""

    def __init__(self, *, calls: int, fail: bool = False) -> None:
        super().__init__([_assistant("done"), _result()])
        self.options: Any = None
        self.calls = calls
        self.fail = fail
        self.results: list[Any] = []

    async def query(self, prompt: str) -> None:
        await super().query(prompt)
        for _ in range(self.calls):
            self.results.append(await _call_registered(self.options))
        if self.fail:
            raise _TurnBoomError("turn failed after relaying")


class _TurnBoomError(RuntimeError):
    pass


async def _spawn_relaying(
    tmp_path: Path, client: _RelayingClient, mcp: _Mcp
) -> tuple[ClaudeCodeSdkAdapter, Any]:
    def factory(options: Any) -> _RelayingClient:
        client.options = options
        return client

    adapter = ClaudeCodeSdkAdapter(
        cwd=tmp_path, client_factory=factory, relay=TurnRelayConfig(enabled=True), relay_mcp=mcp
    )
    handle = await adapter.spawn(_thread_ref(), Role.PROPOSER, _ctx("Bohr"))
    return adapter, handle


@pytest.mark.anyio
async def test_relay_is_live_only_while_a_delivery_is_processing(tmp_path: Path) -> None:
    mcp = _Mcp()
    client = _RelayingClient(calls=4)
    adapter, handle = await _spawn_relaying(tmp_path, client, mcp)

    before = await _call_registered(client.options)  # nothing delivered yet
    assert before.isError is True
    assert before.content[0].text == role_error_text("RelayStaleHead")
    assert mcp.calls == []

    await adapter.deliver_event(handle, _event(author="Fermi", msg_id="msg-7"))
    assert [r.isError for r in client.results] == [False, False, False, True]  # 3 per turn
    assert [a["head_msg_id"] for _, a in mcp.calls] == ["msg-7"] * 3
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
    between = await _call_registered(client.options)  # the turn has ended
    assert between.isError is True
    assert between.content[0].text == role_error_text("RelayStaleHead")
    assert len(mcp.calls) == 3

    client.results.clear()
    await adapter.deliver_event(handle, _event(author="Fermi", msg_id="msg-8"))
    assert [r.isError for r in client.results] == [False, False, False, True]  # a fresh guard
    assert [a["head_msg_id"] for _, a in mcp.calls[3:]] == ["msg-8"] * 3
    assert (await _call_registered(client.options)).isError is True
    assert len(mcp.calls) == 6


@pytest.mark.anyio
async def test_failed_delivery_ends_the_relay_turn(tmp_path: Path) -> None:
    mcp = _Mcp()
    client = _RelayingClient(calls=1, fail=True)
    adapter, handle = await _spawn_relaying(tmp_path, client, mcp)
    with pytest.raises(ClaudeCodeSdkDeliveryError) as info:
        await adapter.deliver_event(handle, _event(author="Fermi", msg_id="msg-7"))
    assert isinstance(info.value.__cause__, _TurnBoomError)
    assert [r.isError for r in client.results] == [False]
    after = await _call_registered(client.options)
    assert after.isError is True
    assert after.content[0].text == role_error_text("RelayStaleHead")
    assert len(mcp.calls) == 1


@pytest.mark.anyio
async def test_transport_refuses_an_unconfirmed_success() -> None:
    turn = RelayTurn("p", "T-o", "msg-1", "Bohr")
    for bad in (
        None,
        {},
        {"msg_id": ""},
        {"msg_id": "   "},
        {"msg_id": " msg-1"},
        {"msg_id": "msg-1\n"},
        {"msg_id": "msg-"},
        {"msg_id": "msg-\uff11\uff12"},  # full-width digits: not a Magickit id
        {"msg_id": 7},
        "ok",
    ):
        post = mcp_relay_post(_Mcp(result=bad))
        with pytest.raises(RelayCallError) as info:
            await post(turn, "T-x", "b")
        assert info.value.error_type is None
    for unconfirmed in ({}, {"msg_id": "   "}):
        tool = RelayTool(turn, lambda *_, r=unconfirmed: _returning(r))
        out = await tool.call({"target": "T-x", "body": "b"})
        assert out["is_error"] is True
        assert out["content"][0]["text"] == role_error_text(None)


async def _returning(result: dict[str, Any]) -> dict[str, Any]:
    return result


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
