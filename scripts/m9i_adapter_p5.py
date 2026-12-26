"""M-9i C4a: run P5 on the options a production adapter's ``spawn`` built.

Thread T-agent-context-redaction-and-post-chokepoint, msg-14157 C4a as narrowed by msg-14160
(option (a)) and go msg-14161. The harness hands this factory to the adapter as
``client_factory``. The only change it makes to the adapter's options is one
``dataclasses.replace(options, hooks=...)``: for every event the adapter's own matchers stay
first, in their order, and the P5 matchers are appended after them. No other field is touched
(``cli_path``, ``env`` / ``M9H_TARGET``, tools, permissions). Both properties are pinned for both
adapters by ``tests/test_m9i_adapter_p5.py``.

The hook dict and every per-event list are new objects (msg-14161 Obj-42-2), so the adapter's
options — the comparison baseline — are never mutated.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Mapping, Sequence
from typing import Any


def append_hooks(options: Any, extra: Mapping[Any, Sequence[Any]]) -> Any:
    """A copy of ``options`` whose hooks are the adapter's, then ``extra``, per event."""
    base: Mapping[Any, Sequence[Any]] = options.hooks or {}
    merged: dict[Any, list[Any]] = {event: list(matchers) for event, matchers in base.items()}
    for event, matchers in extra.items():
        merged[event] = [*merged.get(event, []), *matchers]
    return dataclasses.replace(options, hooks=merged)


class P5ClientFactory:
    """``client_factory`` for either adapter: append the P5 hooks, then build the client.

    ``received`` is the adapter's options object as handed over; ``sent`` is what the client was
    built from. ``make_client`` is where the harness plugs in its recording transport.
    """

    def __init__(
        self, extra_hooks: Mapping[Any, Sequence[Any]], make_client: Callable[[Any], Any]
    ) -> None:
        self._extra = extra_hooks
        self._make_client = make_client
        self.received: list[Any] = []
        self.sent: list[Any] = []

    def __call__(self, options: Any) -> Any:
        self.received.append(options)
        new = append_hooks(options, self._extra)
        self.sent.append(new)
        return self._make_client(new)
