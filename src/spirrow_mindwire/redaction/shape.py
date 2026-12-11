"""Shared shape rules and fixed control outputs for the redaction body and shim.

Standard library only: :mod:`.body` imports this module inside the ``-I`` child process.
"""

from __future__ import annotations

import copy
from collections.abc import Callable
from typing import Any

#: The only two ``stopReason`` values the body or shim may emit (msg-10429 §1). Fixed strings,
#: never a value or part of one (C-8').
STOP_SHAPE_MISMATCH = "shape_mismatch"
STOP_INTERNAL_ERROR = "internal_error"
STOP_REASONS = frozenset({STOP_SHAPE_MISMATCH, STOP_INTERNAL_ERROR})

#: What every string leaf becomes under (alpha) (msg-10309 §2).
REPLACEMENT = "[redacted]"


def stop_output(reason: str) -> dict[str, Any]:
    """A fresh stop result: ``continue: false`` plus one of the two fixed reasons."""
    if reason not in STOP_REASONS:
        reason = STOP_INTERNAL_ERROR
    return {"continue": False, "stopReason": reason}


def same_shape(a: Any, b: Any) -> bool:
    """True iff ``a`` and ``b`` have the same JSON shape.

    Same type at every node (``bool`` is not ``int``), the same key set in every object, the same
    length in every array. Leaf *values* are not compared.
    """
    if type(a) is not type(b):
        return False
    if isinstance(a, dict):
        if set(a) != set(b):
            return False
        return all(same_shape(a[k], b[k]) for k in a)
    if isinstance(a, list):
        return len(a) == len(b) and all(same_shape(x, y) for x, y in zip(a, b, strict=True))
    return a is None or isinstance(a, (str, int, float, bool))


def replace_string_leaves(value: Any) -> Any:
    """(alpha): deep copy, then every ``str`` leaf becomes :data:`REPLACEMENT`. Keys are kept."""
    return _map_leaves(copy.deepcopy(value), lambda s: REPLACEMENT)


def _map_leaves(value: Any, fn: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return fn(value)
    if isinstance(value, dict):
        return {k: _map_leaves(v, fn) for k, v in value.items()}
    if isinstance(value, list):
        return [_map_leaves(v, fn) for v in value]
    return value
