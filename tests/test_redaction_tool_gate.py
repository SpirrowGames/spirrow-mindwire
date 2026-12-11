"""M-9e PreToolUse allow table (gamma) and background deny (delta)."""

from __future__ import annotations

import json
from typing import Any

import anyio
import pytest

from spirrow_mindwire.redaction.hooks import redaction_hooks
from spirrow_mindwire.redaction.tool_gate import DENY_BACKGROUND, DENY_UNLISTED, make_tool_gate

MCP_OK = "mcp__ledger__ledger_get_task"


def _gate(tool_name: Any, tool_input: Any) -> dict[str, Any]:
    cb = make_tool_gate([MCP_OK])

    async def go() -> dict[str, Any]:
        return await cb({"tool_name": tool_name, "tool_input": tool_input}, "t", None)

    return anyio.run(go)


def _reason(out: dict[str, Any]) -> str | None:
    if not out:
        return None
    hso = out["hookSpecificOutput"]
    assert hso["permissionDecision"] == "deny"
    return str(hso["permissionDecisionReason"])


@pytest.mark.parametrize("name", ["Bash", "Read", "Grep", "Glob", MCP_OK])
def test_redactable_tools_run(name: str) -> None:
    assert _gate(name, {"command": "ls"}) == {}


@pytest.mark.parametrize(
    "name", ["Write", "Edit", "WebFetch", "Agent", "mcp__ledger__other", "mcp__x__y", None, 3]
)
def test_unlisted_tools_are_denied(name: Any) -> None:
    assert _reason(_gate(name, {})) == DENY_UNLISTED


@pytest.mark.parametrize("bg", [True, "true", 1, None, "false"])
def test_background_bash_is_denied(bg: Any) -> None:
    assert _reason(_gate("Bash", {"command": "ls", "run_in_background": bg})) == DENY_BACKGROUND


def test_foreground_bash_runs() -> None:
    assert _gate("Bash", {"command": "ls", "run_in_background": False}) == {}
    assert _reason(_gate("Bash", "not a dict")) == DENY_BACKGROUND


def test_deny_reason_echoes_nothing_from_the_input() -> None:
    marker = "MKsynthetic0123456789"
    out = _gate("Write", {"content": marker})
    assert marker not in json.dumps(out)


def test_redaction_hooks_registers_gate_and_shim() -> None:
    hooks = redaction_hooks([MCP_OK])
    assert set(hooks) == {"PreToolUse", "PostToolUse"}
    assert hooks["PostToolUse"][0].timeout is not None
