"""``mindwire-readonly``: each tool forwards to its Magickit namesake, redacted (ADR-2026-12-06-26).

Fake values only (192.0.2.0/24, ``.invalid``). No live Magickit call is made: the client is a fake
that records what it was asked.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest

from spirrow_mindwire.claude_code.tools.readonly_server import (
    CALL_FAILED_TEXT,
    EVENT_KIND_READONLY_TOOL_CALL,
    OUTCOME_CALL_FAILED,
    OUTCOME_OK,
    OUTCOME_WITHHELD,
    READONLY_ALLOWED_TOOLS,
    READONLY_SERVER_NAME,
    READONLY_TOOL_NAMES,
    READONLY_TOOL_SPECS,
    WITHHELD_TEXT,
    build_readonly_mcp_server,
)
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.value_objects import Event, Role

#: The allowlist, written out: a change to it must be a visible diff here.
EXPECTED_TOOLS = frozenset(
    {
        "chatroom_get_thread",
        "chatroom_list_threads",
        "chatroom_list_events",
        "get_identity",
        "get_task",
        "list_tasks",
        "deploy_targets",
        "deploy_status",
        "deploy_history",
        "service_health",
        "host_task_targets",
    }
)

#: Never on the server, whatever else changes (writes, session starts, the side-effecting probe).
FORBIDDEN_TOOLS = frozenset(
    {
        "chatroom_post_message",
        "chatroom_open_thread",
        "chatroom_close_thread",
        "chatroom_mark_read",
        "chatroom_my_unread",
        "resume",
        "begin_task",
        "smart_read",
        "github",
        "github_operations",
        "upsert_identity",
        "summon_set",
        "summon_clear",
        "session_declare",
        "handoff",
        "checkpoint",
        "update_task",
        "complete_task",
        "deploy_request",
        "deploy_approve",
        "deploy_rollback",
        "loop_control_set",
        "loop_control_report_observed",
        "host_task_request",
        "host_probe",
    }
)


class _FakeMagickit:
    def __init__(self, result: Any = None, *, raises: BaseException | None = None) -> None:
        self.result = {"ok": True} if result is None else result
        self.raises = raises
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.raises is not None:
            raise self.raises
        return self.result


def _server(mcp: Any, events: list[Event], role: Role = Role.PROPOSER) -> Any:
    async def on_event(event: Event) -> None:
        events.append(event)

    return build_readonly_mcp_server(mcp, role=role, on_event=on_event)


def _call(server: Any, name: str, arguments: dict[str, Any]) -> Any:
    handler = server["instance"].request_handlers[CallToolRequest]
    request = CallToolRequest(
        method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments)
    )
    return asyncio.run(handler(request)).root


def _listed(server: Any) -> set[str]:
    handler = server["instance"].request_handlers[ListToolsRequest]
    return {t.name for t in asyncio.run(handler(ListToolsRequest(method="tools/list"))).root.tools}


def test_server_is_in_process_and_lists_exactly_the_allowlist() -> None:
    server = _server(_FakeMagickit(), [])
    assert server["type"] == "sdk"
    assert _listed(server) == EXPECTED_TOOLS == READONLY_TOOL_NAMES
    assert not (_listed(server) & FORBIDDEN_TOOLS)
    assert set(READONLY_ALLOWED_TOOLS) == {
        f"mcp__{READONLY_SERVER_NAME}__{name}" for name in EXPECTED_TOOLS
    }


def test_every_tool_has_a_recorded_rationale() -> None:
    assert all(spec.rationale.strip() for spec in READONLY_TOOL_SPECS)


def _valid(prop: dict[str, Any]) -> Any:
    """A value the declared schema accepts (the server validates arguments before the handler)."""
    if "enum" in prop:
        return prop["enum"][-1]
    return {"string": "v", "integer": 1, "boolean": True, "array": ["v"]}[prop["type"]]


@pytest.mark.parametrize("spec", READONLY_TOOL_SPECS, ids=lambda s: s.name)
def test_each_tool_forwards_to_its_magickit_namesake_with_declared_args_only(spec: Any) -> None:
    mcp = _FakeMagickit()
    declared = {key: _valid(prop) for key, prop in spec.input_schema["properties"].items()}
    result = _call(_server(mcp, []), spec.name, {**declared, "smuggled": "x"})
    assert not result.isError
    assert mcp.calls == [(spec.name, declared)]


@pytest.mark.parametrize("name", sorted(FORBIDDEN_TOOLS))
def test_a_tool_outside_the_allowlist_cannot_be_called(name: str) -> None:
    mcp = _FakeMagickit()
    result = _call(_server(mcp, []), name, {})
    assert result.isError
    assert mcp.calls == []


def test_result_is_redacted_and_chatroom_text_stays_readable() -> None:
    mcp = _FakeMagickit(
        {
            "thread": {"thread_id": "T-x", "owner": "Bohr"},
            "messages": [
                {
                    "msg_id": "msg-3",
                    "author": "Bohr",
                    "body": "Deploy reads http://svc.example.invalid:8000/x at 192.0.2.4.\n"
                    "NEXT: Einstein",
                }
            ],
        }
    )
    result = _call(_server(mcp, []), "chatroom_get_thread", {"project": "p", "thread_id": "T-x"})
    payload = json.loads(result.content[0].text)
    assert payload["messages"][0] == {
        "msg_id": "msg-3",
        "author": "Bohr",
        "body": "Deploy reads <ENDPOINT_1> at <IP_1>.\nNEXT: Einstein",
    }
    assert "192.0.2.4" not in result.content[0].text
    assert "example.invalid" not in result.content[0].text


def test_deploy_targets_repo_path_and_health_url_are_replaced() -> None:
    mcp = _FakeMagickit(
        {
            "ok": True,
            "targets": [
                {
                    "name": "svc",
                    "repo_path": "/srv/svc",
                    "services": ["svc"],
                    "health_url": "http://plainhost:9/health",
                    "has_backup": False,
                }
            ],
            "ref": "origin/main",
        }
    )
    text = _call(_server(mcp, []), "deploy_targets", {}).content[0].text
    payload = json.loads(text)
    assert payload["targets"][0]["repo_path"] == "<PATH_1>"
    assert payload["targets"][0]["health_url"] == "<ENDPOINT_1>"
    assert "plainhost" not in text and "/srv/svc" not in text


def test_a_failed_call_returns_a_fixed_error_without_the_exception_text() -> None:
    events: list[Event] = []
    mcp = _FakeMagickit(raises=MagickitMcpError("call to http://192.0.2.8:1/mcp failed"))
    result = _call(_server(mcp, events), "service_health", {})
    assert result.isError
    assert result.content[0].text == CALL_FAILED_TEXT
    assert [e.fields["outcome"] for e in events] == [OUTCOME_CALL_FAILED]


def test_an_unredactable_result_is_withheld() -> None:
    events: list[Event] = []
    mcp = _FakeMagickit({"weird": {"192.0.2.9"}})  # a set is not JSON
    result = _call(_server(mcp, events), "deploy_history", {})
    assert result.isError
    assert result.content[0].text == WITHHELD_TEXT
    assert "192.0.2.9" not in result.content[0].text
    assert [e.fields["outcome"] for e in events] == [OUTCOME_WITHHELD]


def test_each_call_emits_one_event_with_role_and_tool_only() -> None:
    events: list[Event] = []
    _call(
        _server(_FakeMagickit(), events, Role.IMPLEMENTER), "get_identity", {"identity_name": "x"}
    )
    assert len(events) == 1
    event = events[0]
    assert event.kind == EVENT_KIND_READONLY_TOOL_CALL
    assert event.fields == {
        "author": "implementer",
        "role": "implementer",
        "tool": "get_identity",
        "outcome": OUTCOME_OK,
    }


def test_a_raising_event_sink_does_not_change_the_result() -> None:
    async def boom(_event: Event) -> None:
        raise RuntimeError("sink down")

    server = build_readonly_mcp_server(_FakeMagickit(), role=Role.PROPOSER, on_event=boom)
    assert not _call(server, "deploy_targets", {}).isError


def test_the_naysayer_is_refused_the_server() -> None:
    async def on_event(_event: Event) -> None:
        return None

    with pytest.raises(ValueError):
        build_readonly_mcp_server(_FakeMagickit(), role=Role.NAYSAYER, on_event=on_event)


def test_read_tools_guidance_reaches_proposer_and_implementer_but_not_the_naysayer() -> None:
    from spirrow_mindwire.conductor.handoff import READ_TOOLS_GUIDANCE, build_handoff_protocol_block

    assert READ_TOOLS_GUIDANCE in build_handoff_protocol_block(Role.PROPOSER)
    assert READ_TOOLS_GUIDANCE in build_handoff_protocol_block(Role.IMPLEMENTER)
    naysayer = build_handoff_protocol_block(Role.NAYSAYER)
    assert READ_TOOLS_GUIDANCE not in naysayer
    assert "mindwire-readonly" not in naysayer


def test_a_json_text_envelope_from_magickit_is_redacted_structurally() -> None:
    mcp = _FakeMagickit({"content": [{"type": "text", "text": json.dumps({"host": "prodnode"})}]})
    text = _call(_server(mcp, []), "service_health", {}).content[0].text
    assert "prodnode" not in text
