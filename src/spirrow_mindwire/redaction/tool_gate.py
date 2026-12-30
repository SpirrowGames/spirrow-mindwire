"""PreToolUse allow table (gamma) and the background deny (delta) for M-9e.

- (gamma) msg-10309 §2 / msg-10311 §2: only the five redactable tools run — ``Bash``, ``Read``,
  ``Grep``, ``Glob`` (msg-9287 §4, msg-9289 Obj-1-3) and in-process SDK MCP tools named in full
  (``mcp__<server>__<tool>``). Every other tool is denied before it runs, so it produces no
  output.
- Per-role narrowing (M-9f, msg-11907 §1 / msg-11909 §1): a builder passes ``builtins``, a
  subset of :data:`REDACTABLE_BUILTINS`; a built-in outside it is denied like any unlisted tool.
  The first production registration passes no ``Bash`` (B2 unresolved, msg-11907 Obj-13-1).
- (delta) msg-10319 §1: ``Bash`` with ``run_in_background`` set to anything but absent / ``false``
  is denied.

The deny reason is a fixed sentence; no part of the tool input is echoed (C-8'). Its reader is
the model in the same session, through the hook return value.

Pins: ``tests/test_redaction_tool_gate.py``.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from typing import Any

#: The built-in tools measured as redactable (msg-8779 §2).
REDACTABLE_BUILTINS = frozenset({"Bash", "Read", "Grep", "Glob"})

DENY_UNLISTED = "This tool is not on the redaction allow table and cannot run in this session."
DENY_BACKGROUND = "Background Bash (run_in_background) cannot run in this session."

GateCallback = Callable[[Any, "str | None", Any], Awaitable[dict[str, Any]]]


def _deny(reason: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": reason,
        }
    }


def decide(
    tool_name: Any,
    tool_input: Any,
    mcp_full_names: frozenset[str],
    builtins: frozenset[str] = REDACTABLE_BUILTINS,
) -> str | None:
    """``None`` = allowed; otherwise the fixed deny reason."""
    if not isinstance(tool_name, str):
        return DENY_UNLISTED
    if tool_name == "Bash" and "Bash" in builtins:
        bg = tool_input.get("run_in_background", False) if isinstance(tool_input, dict) else True
        return None if bg is False else DENY_BACKGROUND
    if tool_name in builtins or tool_name in mcp_full_names:
        return None
    return DENY_UNLISTED


def make_tool_gate(
    mcp_full_names: Iterable[str] = (), builtins: Iterable[str] = REDACTABLE_BUILTINS
) -> GateCallback:
    """Build the PreToolUse callback. ``mcp_full_names`` are exact ``mcp__server__tool`` names.

    ``builtins`` is intersected with :data:`REDACTABLE_BUILTINS`, so it can only narrow.
    """
    allowed = frozenset(n for n in mcp_full_names if n.startswith("mcp__") and n.count("__") >= 2)
    kept = frozenset(builtins) & REDACTABLE_BUILTINS

    async def tool_gate(input_data: Any, _tool_use_id: str | None, _context: Any) -> dict[str, Any]:
        try:
            data = input_data if isinstance(input_data, dict) else {}
            reason = decide(data.get("tool_name"), data.get("tool_input"), allowed, kept)
            return {} if reason is None else _deny(reason)
        except Exception:
            return _deny(DENY_UNLISTED)

    return tool_gate
