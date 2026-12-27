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


P5_TOOLS = ("Read", "Bash")


@dataclasses.dataclass
class AdapterSession:
    """What :func:`adapter_session` hands back: the connected client and its transport."""

    adapter: Any
    handle: Any
    client: Any
    transport: Any
    factory: P5ClientFactory


async def adapter_session(
    kind: str,
    cwd: Any,
    extra_hooks: Mapping[Any, Sequence[Any]],
    make_client: Callable[[Any], tuple[Any, Any]],
    *,
    process_env: Mapping[str, str],
    base_url: str,
    model: str,
    cli_path: Any,
    launcher_path: Any,
    launcher: str = "on",
) -> AdapterSession:
    """Spawn one session through ``kind``'s production ``spawn`` ("sdk" or "implementer").

    ``make_client(options)`` returns ``(client, transport)``; the adapter gets the client.
    ``process_env`` is set in this process only while ``spawn`` connects (the SDK lays
    ``options.env`` over the process environment, so nothing in the adapter's options is
    rebuilt) and restored afterwards. ``base_url`` is the implementer adapter's own
    ``inference_base_url`` setting; ``cli_path`` is the CLI the launcher entry targets and
    ``launcher_path`` the launcher (``job_launcher_path``).
    """
    import os

    from spirrow_mindwire.ports import SpawnContext
    from spirrow_mindwire.value_objects import Role, ThreadRef

    made: list[tuple[Any, Any]] = []

    def build(options: Any) -> Any:
        made.append(make_client(options))
        return made[-1][0]

    factory = P5ClientFactory(extra_hooks, build)
    kw: dict[str, Any] = {
        "cwd": cwd,
        "cli_path": cli_path,
        "client_factory": factory,
        "job_launcher": launcher,
        "job_launcher_path": launcher_path,
        "model": model,
    }
    if kind == "sdk":
        from spirrow_mindwire.adapters.claude_code_sdk import ClaudeCodeSdkAdapter

        # this adapter's default is ``tools=[]`` (no built-in at all); P5 needs Read and Bash.
        # They are adapter settings (msg-14159's table), not a change to the built options.
        adapter: Any = ClaudeCodeSdkAdapter(
            builtin_tools=P5_TOOLS, allowed_tools=list(P5_TOOLS), **kw
        )
    elif kind == "implementer":
        from spirrow_mindwire.adapters import _sdk_job_hook
        from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter
        from spirrow_mindwire.obligations import load_manifest

        # production's composition root installs the SDK spawn hook before the first
        # implementer spawn (loop_runner.py:545); the harness follows the same start-up step.
        _sdk_job_hook.install_hook()

        adapter = ImplementerSdkAdapter(
            obligations=load_manifest(), inference_base_url=base_url, **kw
        )
    else:
        raise ValueError(f"unknown adapter kind: {kind!r}")

    async def _noop(_x: object) -> None:
        return None

    role = Role.IMPLEMENTER
    ctx = SpawnContext(on_reply=_noop, on_event_log=_noop, own_role=role, own_instance_id="m9i")
    ref = ThreadRef(project_id="m9i", thread_id="01JM9ID2", chatroom_uri="mc://m9i/d2")
    saved = {k: os.environ.get(k) for k in process_env}
    os.environ.update(process_env)
    try:
        handle = await adapter.spawn(ref, role, ctx)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
    client, transport = made[-1]
    return AdapterSession(adapter, handle, client, transport, factory)
