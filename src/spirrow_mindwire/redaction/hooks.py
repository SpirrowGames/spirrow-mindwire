"""The ``ClaudeAgentOptions.hooks`` entry for M-9e: tool gate (PreToolUse) + redaction shim.

The shim module is imported at the top of this module, so a broken shim import fails the
builder before any session starts (msg-11017 §3 S3e; pinned by
``tests/test_redaction_shim.py::test_s3e_shim_import_failure_fails_the_builder``).
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from typing import Any, cast

from claude_agent_sdk import HookMatcher
from claude_agent_sdk.types import HookCallback

from spirrow_mindwire.redaction.shim import (
    HOOK_MATCHER_TIMEOUT_S,
    SHIM_TIMEOUT_S,
    make_redaction_shim,
)
from spirrow_mindwire.redaction.tool_gate import REDACTABLE_BUILTINS, make_tool_gate


def redaction_hooks(
    mcp_full_names: Iterable[str] = (),
    *,
    builtins: Iterable[str] = REDACTABLE_BUILTINS,
    body_argv: Sequence[str] | None = None,
    shim_timeout_s: float = SHIM_TIMEOUT_S,
) -> dict[Any, list[HookMatcher]]:
    """PreToolUse gate on every tool, PostToolUse shim on every tool that the gate lets run."""
    return {
        "PreToolUse": [
            HookMatcher(
                matcher=None, hooks=[cast(HookCallback, make_tool_gate(mcp_full_names, builtins))]
            )
        ],
        "PostToolUse": [
            HookMatcher(
                matcher=None,
                hooks=[
                    cast(HookCallback, make_redaction_shim(body_argv, timeout_s=shim_timeout_s))
                ],
                timeout=HOOK_MATCHER_TIMEOUT_S,
            )
        ],
    }
