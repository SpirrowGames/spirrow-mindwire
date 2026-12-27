"""M-9i C4a: the P5 client factory changes only ``hooks``, and only by appending.

msg-14157 C4a, msg-14160 (a), msg-14161 Obj-42-2. Both adapters' real ``spawn`` builds the
options; the factory sees them, and the client build is stopped right after.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import sys
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import HookMatcher

from spirrow_mindwire.adapters.claude_code_sdk import ClaudeCodeSdkAdapter

ROOT = Path(__file__).resolve().parents[1]


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


p5 = _load("m9i_adapter_p5")


async def _cb(_d: Any, _t: Any, _c: Any) -> dict[str, Any]:
    return {}


EXTRA = {
    "PreToolUse": [HookMatcher(matcher=None, hooks=[_cb])],  # type: ignore[list-item]
    "PostToolUse": [HookMatcher(matcher=None, hooks=[_cb])],  # type: ignore[list-item]
}


class _StopError(Exception):
    pass


class _Snapshot:
    """The adapter's options as received, saved before the factory touches anything."""

    def __init__(self) -> None:
        self.hooks: dict[Any, list[Any]] = {}
        self.env: dict[str, str] = {}

    def take(self, options: Any) -> None:
        self.hooks = {e: list(m) for e, m in (options.hooks or {}).items()}
        self.env = dict(options.env)


def _factory(snap: _Snapshot) -> Any:
    def make(_opts: Any) -> Any:
        raise _StopError

    f = p5.P5ClientFactory(EXTRA, make)
    inner = f.__call__

    def call(options: Any) -> Any:
        snap.take(options)
        return inner(options)

    f.call = call
    return f


def _files(tmp_path: Path) -> tuple[Path, Path]:
    launcher, cli = tmp_path / "launcher.exe", tmp_path / "claude.exe"
    launcher.write_bytes(b"x")
    cli.write_bytes(b"x")
    return launcher, cli


def _spawn(adapter: Any) -> None:
    import asyncio

    from spirrow_mindwire.ports import SpawnContext
    from spirrow_mindwire.value_objects import Role, ThreadRef

    async def _noop(_x: object) -> None:
        return None

    ctx = SpawnContext(
        on_reply=_noop, on_event_log=_noop, own_role=Role.IMPLEMENTER, own_instance_id="i"
    )
    ref = ThreadRef(project_id="p", thread_id="01JTHREAD", chatroom_uri="mc://t/1")
    with pytest.raises(Exception):  # noqa: B017 - either adapter's own wrapping of _StopError
        asyncio.run(adapter.spawn(ref, Role.IMPLEMENTER, ctx))


def _adapter(kind: str, tmp_path: Path, factory: Any) -> Any:
    launcher, cli = _files(tmp_path)
    kw: dict[str, Any] = {
        "cwd": tmp_path,
        "cli_path": cli,
        "client_factory": factory.call,
        "job_launcher": "on",
        "job_launcher_path": launcher,
    }
    if kind == "sdk":
        return ClaudeCodeSdkAdapter(**kw)
    from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter
    from spirrow_mindwire.obligations import load_manifest

    return ImplementerSdkAdapter(
        obligations=load_manifest(), inference_base_url="https://api.anthropic.com", **kw
    )


@pytest.mark.parametrize("kind", ["sdk", "implementer"])
def test_only_hooks_change_and_launcher_fields_survive(tmp_path: Path, kind: str) -> None:
    snap = _Snapshot()
    factory = _factory(snap)
    _spawn(_adapter(kind, tmp_path, factory))
    assert len(factory.received) == 1 and len(factory.sent) == 1
    got, sent = factory.received[0], factory.sent[0]
    for f in dataclasses.fields(got):
        if f.name != "hooks":
            assert getattr(sent, f.name) == getattr(got, f.name), f.name
    assert str(sent.cli_path) == str(tmp_path / "launcher.exe")
    assert sent.env == snap.env and sent.env["M9H_TARGET"] == str(tmp_path / "claude.exe")


@pytest.mark.parametrize("kind", ["sdk", "implementer"])
def test_adapter_hooks_stay_first_and_only_p5_is_appended(tmp_path: Path, kind: str) -> None:
    snap = _Snapshot()
    factory = _factory(snap)
    _spawn(_adapter(kind, tmp_path, factory))
    got, sent = factory.received[0], factory.sent[0]
    assert snap.hooks, "the adapter must have hooks of its own for this to mean anything"
    for event in {*snap.hooks, *EXTRA}:
        before = snap.hooks.get(event, [])
        after = sent.hooks[event]
        assert after[: len(before)] == before
        assert after[len(before) :] == EXTRA.get(event, [])
    # the baseline is not mutated (Obj-42-2)
    assert {e: list(m) for e, m in got.hooks.items()} == snap.hooks
    assert sent.hooks is not got.hooks
    for event in got.hooks:
        assert sent.hooks[event] is not got.hooks[event]


class _FakeClient:
    """Connects without a CLI; records the process env the SDK would have laid options over."""

    def __init__(self) -> None:
        self.seen_env: str | None = None

    async def connect(self, *_a: Any, **_k: Any) -> None:
        import os

        self.seen_env = os.environ.get("M9I_TEST_PROC_ENV")

    async def disconnect(self) -> None:
        return None

    async def query(self, *_a: Any, **_k: Any) -> None:
        return None

    async def receive_response(self) -> Any:  # pragma: no cover - not driven here
        if False:
            yield None

    async def get_server_info(self) -> dict[str, Any]:
        return {}


@pytest.mark.parametrize("kind", ["sdk", "implementer"])
def test_adapter_session_spawns_through_the_adapter(
    tmp_path: Path, kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import asyncio
    import os

    monkeypatch.delenv("M9I_TEST_PROC_ENV", raising=False)
    from spirrow_mindwire.adapters import _sdk_job_hook

    installs: list[int] = []
    monkeypatch.setattr(_sdk_job_hook, "install_hook", lambda: installs.append(1))
    launcher, cli = _files(tmp_path)
    fake, transport = _FakeClient(), object()
    sess = asyncio.run(
        p5.adapter_session(
            kind,
            tmp_path,
            EXTRA,
            lambda _o: (fake, transport),
            process_env={"M9I_TEST_PROC_ENV": "1"},
            base_url="http://127.0.0.1:9",
            model="claude-test",
            cli_path=cli,
            launcher_path=launcher,
        )
    )
    # the adapter's own spawn called the factory once and connected the client it returned
    assert len(sess.factory.received) == 1 and sess.client is fake
    assert sess.transport is transport and sess.handle is not None
    assert fake.seen_env == "1" and "M9I_TEST_PROC_ENV" not in os.environ
    sent = sess.factory.sent[0]
    assert str(sent.cli_path) == str(launcher) and sent.env["M9H_TARGET"] == str(cli)
    for event, matchers in EXTRA.items():
        assert sent.hooks[event][-len(matchers) :] == matchers
    # only the implementer start-up installs the SDK spawn hook (loop_runner.py:545)
    assert installs == ([1] if kind == "implementer" else [])


def test_adapter_session_rejects_an_unknown_kind(tmp_path: Path) -> None:
    import asyncio

    with pytest.raises(ValueError, match="unknown adapter kind"):
        asyncio.run(
            p5.adapter_session(
                "other",
                tmp_path,
                EXTRA,
                lambda _o: (None, None),
                process_env={},
                base_url="",
                model="m",
                cli_path=tmp_path,
                launcher_path=tmp_path,
            )
        )


# --------------------------------------------------------------- M-9i D2-r gate record (msg-14538)

h = _load("m9e_session_harness")


def _gate_inputs() -> list[dict[str, Any]]:
    return [
        {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {"file_path": "a"}},
        {"hook_event_name": "PreToolUse", "tool_name": "Bash", "tool_input": {"command": "ls"}},
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__x__y", "tool_input": {}},
        {"hook_event_name": "PreToolUse", "tool_name": "NoSuchTool", "tool_input": {}},
    ]


def test_record_gate_passes_verdict_through() -> None:
    """Wrapping the P5 gate changes neither its verdict nor its exception; it only records."""
    import asyncio

    plain = h.hooks_with(h.Ledger(), "m", redact=False)["PreToolUse"]
    lg = h.Ledger()
    h.GATE_EVENTS.clear()
    rec = h.hooks_with(lg, "m", redact=False, gate_record=True)["PreToolUse"]
    assert [(m.matcher, m.timeout, len(m.hooks)) for m in rec] == [
        (m.matcher, m.timeout, len(m.hooks)) for m in plain
    ]
    calls = 0
    for pm, rm in zip(plain, rec, strict=True):
        for pcb, rcb in zip(pm.hooks, rm.hooks, strict=True):
            assert rcb is not pcb
            for i, data in enumerate(_gate_inputs()):
                want = asyncio.run(pcb(data, f"t{i}", None))
                got = asyncio.run(rcb(data, f"t{i}", None))
                assert got == want
                calls += 1
    assert calls and len(lg.of("gate_start")) == calls == len(lg.of("gate_end"))
    assert [k for k, _t, _n in h.GATE_EVENTS].count("start") == calls

    async def boom(_d: Any, _t: Any, _c: Any) -> Any:
        raise _StopError

    lg2 = h.Ledger()
    h.GATE_EVENTS.clear()
    with pytest.raises(_StopError):
        asyncio.run(h.record_gate(boom, lg2)({}, "tx", None))
    assert [n for _s, n in lg2.of("gate_end")] == [{"raised": 1}]
    assert [k for k, t, _n in h.GATE_EVENTS if t == "tx"] == ["start", "raise"]


def test_gate_fired_on_x() -> None:
    """Counted only when X's own tool_use_id has both a gate start and an end."""
    x = {"tool_use_sent_ns": [("X", 1), ("Y", 2)]}
    assert h.gate_fired_on_x({**x, "gate_hooks": [("start", "X", 1), ("return", "X", 2)]}) == 1
    assert h.gate_fired_on_x({**x, "gate_hooks": [("start", "X", 1), ("raise", "X", 2)]}) == 1
    assert h.gate_fired_on_x({**x, "gate_hooks": [("start", "Y", 1), ("return", "Y", 2)]}) == 0
    assert h.gate_fired_on_x({**x, "gate_hooks": [("start", "X", 1)]}) == 0
    assert h.gate_fired_on_x({**x}) == 0
    assert h.gate_fired_on_x({"gate_hooks": [("start", "X", 1), ("return", "X", 2)]}) == 0
