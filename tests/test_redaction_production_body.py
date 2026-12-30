"""M-9f production redaction body and per-role gate.

Thread T-agent-context-redaction-and-post-chokepoint.

Case names follow the thread: P2 / P4 / P6(c) (msg-11905 §4, msg-11907 §3, msg-11909 §3).
Every value here is synthetic (TEST-NET address, fake token shape); none is real (C-42).
The per-tool P6 fixtures come from the P1 session capture and are added with it.
"""

from __future__ import annotations

import json
import secrets
from typing import Any

import anyio
import pytest

from spirrow_mindwire.redaction import body
from spirrow_mindwire.redaction.shape import same_shape
from spirrow_mindwire.redaction.tool_gate import DENY_UNLISTED, make_tool_gate

SHAPE_MISMATCH = {"continue": False, "stopReason": "shape_mismatch"}
INTERNAL = {"continue": False, "stopReason": "internal_error"}


def _token() -> str:
    return "ghp_" + secrets.token_hex(16)


def _input(response: Any) -> dict[str, Any]:
    return {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_response": response}


def _updated(out: dict[str, Any]) -> Any:
    return out["hookSpecificOutput"]["updatedToolOutput"]


def test_rule_hits_are_replaced_and_other_values_and_keys_kept() -> None:
    tok = _token()
    sha = secrets.token_hex(20)
    response = {
        "file": {"filePath": "src/spirrow_mindwire/x.py", "numLines": 2},
        "content": f"addr 192.0.2.10 key {tok} commit {sha} plain words",
    }
    out = body.decide(_input(response))
    updated = _updated(out)
    assert same_shape(response, updated)
    text = updated["content"]
    assert "192.0.2.10" not in text and tok not in text
    assert sha in text and "plain words" in text
    assert updated["file"] == response["file"]


def test_nothing_to_redact_still_returns_the_replacement_form() -> None:
    response = {"content": "hello", "n": 1}
    assert _updated(body.decide(_input(response))) == response


def test_p2_key_hitting_a_rule_is_shape_mismatch() -> None:
    response = {"files": {"192.0.2.10": "x"}}
    assert body.decide(_input(response)) == SHAPE_MISMATCH


def test_redaction_error_is_internal_error() -> None:
    deep: Any = "x"
    for _ in range(500):
        deep = [deep]
    assert body.decide(_input({"content": deep})) == INTERNAL


def test_p6c_placeholder_only_input_is_unchanged() -> None:
    response = {"content": "<HOST_1> <IP_1> <PATH_2> <ENDPOINT_1> <REDACTED>"}
    assert _updated(body.decide(_input(response))) == response


def test_p6c_mixed_input_keeps_placeholders_and_replaces_raw_values() -> None:
    tok = _token()
    response = {"content": f"<HOST_1> at 192.0.2.10, <REDACTED> then {tok}"}
    text = _updated(body.decide(_input(response)))["content"]
    assert text.startswith("<HOST_1> at ")
    assert "<REDACTED> then " in text
    assert "192.0.2.10" not in text and tok not in text


def test_body_stdout_is_one_json_object() -> None:
    import io

    raw = json.dumps(_input({"content": "192.0.2.10"})).encode()
    out = io.BytesIO()
    assert body.run(io.BytesIO(raw), out) == 0
    assert (
        "192.0.2.10"
        not in json.loads(out.getvalue())["hookSpecificOutput"]["updatedToolOutput"]["content"]
    )


def _gate(builtins: frozenset[str], name: str, tool_input: Any = None) -> dict[str, Any]:
    gate = make_tool_gate((), builtins)

    async def go() -> dict[str, Any]:
        return await gate({"tool_name": name, "tool_input": tool_input or {}}, None, None)

    return anyio.run(go)


def test_gate_without_bash_denies_bash_as_unlisted() -> None:
    out = _gate(frozenset({"Read", "Grep", "Glob"}), "Bash", {"command": "ls"})
    assert out["hookSpecificOutput"]["permissionDecisionReason"] == DENY_UNLISTED
    assert _gate(frozenset({"Read", "Grep", "Glob"}), "Read") == {}


def test_gate_builtins_can_only_narrow() -> None:
    out = _gate(frozenset({"Read", "Write"}), "Write")
    assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


def test_p4_bundled_cli_is_the_measured_version() -> None:
    """M-9e/M-9f results hold for this CLI only; a bump must fail here and force a re-measure."""
    from claude_agent_sdk._cli_version import __cli_version__

    assert __cli_version__ == "2.1.133"


# --------------------------------------------------------------------------- P6 per tool
# Shapes captured by the P1 session (harness .m9e/p1_shapes.json, SDK 0.1.77 / CLI 2.1.133),
# re-made with synthetic values (msg-11907 §3 P6). Each checks (a) rule hits replaced and
# (b) other values, keys and structure kept.
_SHA = "0123456789abcdef0123456789abcdef01234567"
_REL = "src/spirrow_mindwire/redaction/body.py"


def _p6(response: dict[str, Any], raw: tuple[str, ...], kept: tuple[str, ...]) -> None:
    updated = _updated(body.decide(_input(response)))
    assert same_shape(response, updated)
    text = json.dumps(updated)
    for v in raw:
        assert v not in text
    for v in kept:
        assert v in text


def test_p6_read_shape() -> None:
    tok = _token()
    response = {
        "type": "text",
        "file": {
            "filePath": "/home/m9fhost/work/m9f_data.txt",
            "content": f"addr 192.0.2.10 key {tok} host build.m9f-example.com\n{_REL} {_SHA}",
            "numLines": 2,
            "startLine": 1,
            "totalLines": 2,
        },
    }
    _p6(response, ("192.0.2.10", tok, "build.m9f-example.com", "/home/m9fhost"), (_REL, _SHA))


def test_p6_grep_shape() -> None:
    tok = _token()
    response = {
        "mode": "content",
        "content": f"/home/m9fhost/work/a.txt:1:addr 192.0.2.10 key {tok}\n{_REL}:2:{_SHA}",
        "filenames": [],
        "numFiles": 2,
        "numLines": 2,
    }
    _p6(response, ("192.0.2.10", tok, "/home/m9fhost"), (_REL, _SHA))


def test_p6_glob_shape() -> None:
    response = {
        "durationMs": 3,
        "filenames": ["/home/m9fhost/work/m9f_data.txt", _REL],
        "numFiles": 2,
        "truncated": False,
    }
    _p6(response, ("/home/m9fhost",), (_REL,))


# MCP shapes captured by the P1 session on synthetic backends (harness .m9e/p1_mcp_shapes.json,
# run at 65e3019c on 2026-12-11, SDK 0.1.77 / CLI 2.1.133): all 14 proposer MCP full names, each
# a list of ``{"type": str, "text": str}`` content blocks (msg-11909 §1, msg-11916 §2 item 2).
_MCP_CAPTURED = (
    "mcp__mindwire-deploy-facts__deploy_records",
    "mcp__mindwire-deploy-facts__deployed_contains",
    "mcp__mindwire-deploy-facts__material_push_records",
    "mcp__mindwire-readonly__chatroom_get_thread",
    "mcp__mindwire-readonly__chatroom_list_events",
    "mcp__mindwire-readonly__chatroom_list_threads",
    "mcp__mindwire-readonly__deploy_history",
    "mcp__mindwire-readonly__deploy_status",
    "mcp__mindwire-readonly__deploy_targets",
    "mcp__mindwire-readonly__get_identity",
    "mcp__mindwire-readonly__get_task",
    "mcp__mindwire-readonly__host_task_targets",
    "mcp__mindwire-readonly__list_tasks",
    "mcp__mindwire-readonly__service_health",
)


def test_p6_every_proposer_mcp_name_has_a_captured_shape() -> None:
    """A name added to either server without a session capture fails here (msg-11909 §1)."""
    from spirrow_mindwire.claude_code.tools.deploy_facts_server import DEPLOY_FACTS_ALLOWED_TOOLS
    from spirrow_mindwire.claude_code.tools.readonly_server import READONLY_ALLOWED_TOOLS

    assert set(_MCP_CAPTURED) == set(READONLY_ALLOWED_TOOLS) | set(DEPLOY_FACTS_ALLOWED_TOOLS)


@pytest.mark.parametrize("name", _MCP_CAPTURED)
def test_p6_mcp_content_block_shape(name: str) -> None:
    tok = _token()
    payload = {
        "id": "msg-1",
        "body": f"addr 192.0.2.10 key {tok} path /home/m9fhost/conf/app.toml"
        f" host build.m9f-example.com see {_REL} commit {_SHA} already <HOST_1>",
        "items": [{"note": "ordinary words", "n": 3}],
    }
    response = [{"type": "text", "text": json.dumps(payload)}]
    updated = _updated(body.decide({**_input(response), "tool_name": name}))
    assert same_shape(response, updated)
    assert updated[0]["type"] == "text"
    text = updated[0]["text"]
    for v in ("192.0.2.10", tok, "/home/m9fhost", "build.m9f-example.com"):
        assert v not in text
    for v in (_REL, _SHA, "<HOST_1>", "ordinary words", '"items"', '"note"'):
        assert v in text
    # #688 gate Obj-1-5: the embedded JSON survives as JSON, with its structure and the
    # unaffected fields unchanged.
    decoded = json.loads(text)
    assert same_shape(payload, decoded)
    assert set(decoded) == set(payload)
    assert decoded["id"] == "msg-1"
    assert decoded["items"] == [{"note": "ordinary words", "n": 3}]
    for v in (_REL, _SHA, "<HOST_1>"):
        assert v in decoded["body"]
