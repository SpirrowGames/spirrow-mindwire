"""The PostToolUse redaction hook body, run as ``python -I -m spirrow_mindwire.redaction.body``.

Contract (msg-11019 §1 "本体の要件"): read one JSON hook input from stdin, write exactly one JSON
object to stdout, exit 0. Its stderr is discarded by the shim, so nothing written there reaches
the session; it writes nothing there on purpose either (C-36: no diagnostic channel).

Output (msg-10429 §1):

- replacement — ``{"hookSpecificOutput": {"hookEventName": "PostToolUse",
  "updatedToolOutput": <(alpha) of tool_response>}}``
- the replacement's shape differs from ``tool_response`` (beta) — ``{"continue": false,
  "stopReason": "shape_mismatch"}``
- anything else goes wrong — ``{"continue": false, "stopReason": "internal_error"}``

Standard library plus :mod:`.shape` only.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import IO, Any

from spirrow_mindwire.redaction.shape import (
    STOP_INTERNAL_ERROR,
    STOP_SHAPE_MISMATCH,
    replace_string_leaves,
    same_shape,
    stop_output,
)

Transform = Callable[[Any], Any]


def decide(hook_input: Any, transform: Transform = replace_string_leaves) -> dict[str, Any]:
    """The body's decision for one hook input. ``transform`` is the replacement step.

    Production always uses (alpha); the sandbox passes a shape-breaking transform to drive S1
    through this same self-check (msg-10311 §2 S1, msg-10429 §2 condition 5).
    """
    if not isinstance(hook_input, dict) or "tool_response" not in hook_input:
        return stop_output(STOP_INTERNAL_ERROR)
    original = hook_input["tool_response"]
    replaced = transform(original)
    if not same_shape(original, replaced):
        return stop_output(STOP_SHAPE_MISMATCH)
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": replaced}}


def run(stdin: IO[bytes], stdout: IO[bytes], transform: Transform = replace_string_leaves) -> int:
    """Read one hook input (UTF-8 JSON bytes), write one decision as ASCII JSON bytes.

    Bytes on both ends so the child's locale encoding never matters. Any failure writes the
    fixed internal_error.
    """
    try:
        result = decide(json.loads(stdin.read()), transform)
    except Exception:
        result = stop_output(STOP_INTERNAL_ERROR)
    stdout.write(json.dumps(result, ensure_ascii=True).encode("ascii"))
    stdout.flush()
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through the shim's child process
    sys.exit(run(sys.stdin.buffer, sys.stdout.buffer))
