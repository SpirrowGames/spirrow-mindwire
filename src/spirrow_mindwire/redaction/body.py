"""The PostToolUse redaction hook body, run as ``python -I -m spirrow_mindwire.redaction.body``.

Contract (msg-11019 §1 "本体の要件"): read one JSON hook input from stdin, write exactly one JSON
object to stdout, exit 0. Its stderr is discarded by the shim, so nothing written there reaches
the session; it writes nothing there on purpose either (C-36: no diagnostic channel).

Production transform (M-9f, msg-11905 §1): a deep copy of ``tool_response`` whose string leaves
are rewritten by the :mod:`spirrow_mindwire.magickit.readonly_redact` rules (ADR-2026-12-06-26).
That walker also rewrites dict keys; a rewritten key changes the shape, so a key that hits a rule
ends in ``shape_mismatch`` instead of a rewritten key (msg-11905 §1; pinned by
``tests/test_redaction_production_body.py::test_p2_key_hitting_a_rule_is_shape_mismatch``). A
:class:`~spirrow_mindwire.magickit.readonly_redact.RedactionError` ends in ``internal_error``.
The M-9e measurement transform (every string leaf replaced) is reachable only through
:mod:`.body_measure`.

Output (msg-10429 §1):

- replacement — ``{"hookSpecificOutput": {"hookEventName": "PostToolUse",
  "updatedToolOutput": <redacted copy of tool_response>}}``
- the replacement's shape differs from ``tool_response`` (beta) — ``{"continue": false,
  "stopReason": "shape_mismatch"}``
- anything else goes wrong — ``{"continue": false, "stopReason": "internal_error"}``

Standard library plus :mod:`.shape` and :mod:`~spirrow_mindwire.magickit.readonly_redact`.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from typing import IO, Any

from spirrow_mindwire.redaction.shape import (
    STOP_INTERNAL_ERROR,
    STOP_SHAPE_MISMATCH,
    same_shape,
    stop_output,
)

Transform = Callable[[Any], Any]


def redact_tool_response(value: Any) -> Any:
    """The production transform: one fresh ``Redactor`` per call (numbering restarts per call)."""
    from spirrow_mindwire.magickit.readonly_redact import redact_result

    return redact_result(value)


def bare_magickit_package() -> None:
    """Child process only: make ``spirrow_mindwire.magickit`` a bare package before the import.

    ``magickit/__init__`` imports the conductor chain, which reads the home directory and much
    else the cut-down child env does not carry; ``readonly_redact`` itself is standard library
    only. Registering the package without running its ``__init__`` loads just that module.
    Never called in a process that uses the real package (it would shadow it). Pinned by
    ``tests/test_redaction_shim.py::test_s0_production_argv_from_an_unrelated_cwd``.
    """
    import importlib.machinery
    import types
    from pathlib import Path

    import spirrow_mindwire

    name = "spirrow_mindwire.magickit"
    if name in sys.modules:
        return
    where = str(Path(spirrow_mindwire.__file__).parent / "magickit")
    init = str(Path(where) / "__init__.py")
    # The loader is never run; it is what ``importlib.resources`` asks for the TLD data file.
    loader = importlib.machinery.SourceFileLoader(name, init)
    spec = importlib.machinery.ModuleSpec(name, loader, origin=init, is_package=True)
    spec.submodule_search_locations = [where]
    pkg = types.ModuleType(name)
    pkg.__spec__ = spec
    pkg.__path__ = [where]
    pkg.__package__ = name
    pkg.__file__ = init
    pkg.__loader__ = loader
    sys.modules[name] = pkg


def decide(hook_input: Any, transform: Transform = redact_tool_response) -> dict[str, Any]:
    """The body's decision for one hook input. ``transform`` is the replacement step.

    Production uses :func:`redact_tool_response`; the measurement body passes (alpha), and the
    sandbox passes a shape-breaking transform to drive S1 through this same self-check
    (msg-10311 §2 S1, msg-10429 §2 condition 5).
    """
    if not isinstance(hook_input, dict) or "tool_response" not in hook_input:
        return stop_output(STOP_INTERNAL_ERROR)
    original = hook_input["tool_response"]
    try:
        replaced = transform(original)
    except Exception:  # RedactionError and anything else in the walk: fail closed
        return stop_output(STOP_INTERNAL_ERROR)
    if not same_shape(original, replaced):
        return stop_output(STOP_SHAPE_MISMATCH)
    return {"hookSpecificOutput": {"hookEventName": "PostToolUse", "updatedToolOutput": replaced}}


def run(stdin: IO[bytes], stdout: IO[bytes], transform: Transform = redact_tool_response) -> int:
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
    bare_magickit_package()
    sys.exit(run(sys.stdin.buffer, sys.stdout.buffer))
