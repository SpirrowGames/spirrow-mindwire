"""M-9e redaction body + shim (thread T-agent-context-redaction-and-post-chokepoint).

Case names follow the thread: S0 (msg-11021 §2), S3a-S3e (msg-11019 §2), S3f (msg-11021 §2),
the stop / replacement tables (msg-10433 §1). Markers are synthetic, generated here; assertions
count them and never print them (C-42).
"""

from __future__ import annotations

import importlib
import json
import os
import secrets
import sys
import time
from pathlib import Path
from typing import Any

import anyio
import psutil
import pytest

from spirrow_mindwire.redaction import body, shim
from spirrow_mindwire.redaction.shape import REPLACEMENT, replace_string_leaves, same_shape

INTERNAL = {"continue": False, "stopReason": "internal_error"}


def _marker() -> str:
    # A synthetic token shape the production rules redact (M-9f regression, msg-11907 §3).
    return "ghp_" + secrets.token_hex(16)


def _hook_input(marker: str) -> dict[str, Any]:
    return {
        "hook_event_name": "PostToolUse",
        "tool_name": "Bash",
        "tool_input": {"command": "cat f"},
        "tool_use_id": "toolu_1",
        "tool_response": {
            "stdout": f"line {marker} end",
            "stderr": "",
            "interrupted": False,
            "nested": [{"k": marker, "n": 3, "f": 1.5, "z": None}],
        },
    }


def _call(cb: shim.HookCallback, data: Any) -> dict[str, Any]:
    async def go() -> dict[str, Any]:
        return await cb(data, "toolu_1", None)

    return anyio.run(go)


def _script(tmp_path: Path, name: str, src: str) -> list[str]:
    p = tmp_path / name
    p.write_text(src, encoding="utf-8")
    return [sys.executable, "-I", str(p.resolve())]


# --------------------------------------------------------------------------- body (alpha)/(beta)
def test_body_redacts_rule_hits_and_keeps_shape() -> None:
    m = _marker()
    data = _hook_input(m)
    out = body.decide(data)
    updated = out["hookSpecificOutput"]["updatedToolOutput"]
    assert same_shape(data["tool_response"], updated)
    assert m not in json.dumps(out)
    assert updated["stdout"] == "line <REDACTED> end"
    assert updated["interrupted"] is False


def test_measurement_body_replaces_every_string_leaf() -> None:
    m = _marker()
    out = body.decide(_hook_input(m), transform=replace_string_leaves)
    assert out["hookSpecificOutput"]["updatedToolOutput"]["stdout"] == REPLACEMENT


def test_measurement_body_argv_runs_the_measurement_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    data = _hook_input(_marker())
    out = _call(shim.make_redaction_shim(shim.measurement_body_argv()), data)
    assert out["hookSpecificOutput"]["updatedToolOutput"]["stdout"] == REPLACEMENT


def test_body_shape_breaking_transform_stops_with_shape_mismatch() -> None:
    out = body.decide(_hook_input(_marker()), transform=lambda v: {"other": 1})
    assert out == {"continue": False, "stopReason": "shape_mismatch"}


def test_body_without_tool_response_is_internal_error() -> None:
    assert body.decide({"tool_name": "Bash"}) == INTERNAL
    assert body.decide(None) == INTERNAL


# --------------------------------------------------------------------------- classify tables
@pytest.mark.parametrize(
    "raw",
    [
        b"null",
        b"{}",
        b'{"continue":"false"}',
        b'{"continue":false,"stopReason":"shape_mismatch","extra":1}',
        b'{"continue":false,"stopReason":"shape_mismatch: x"}',
        b'{"continue":0,"stopReason":"internal_error"}',
        b'{"hookSpecificOutput":{"hookEventName":"PostToolUse","updatedToolOutput":{}}}',
        b'{"continue":"true","hookSpecificOutput":{"hookEventName":"PostToolUse",'
        b'"updatedToolOutput":{"a":"x"}}}',
        b'{"hookSpecificOutput":{"hookEventName":"PreToolUse","updatedToolOutput":{"a":"x"}}}',
        b'{"hookSpecificOutput":{"hookEventName":"PostToolUse","updatedToolOutput":{"a":"x"},'
        b'"additionalContext":"y"}}',
    ],
)
def test_classify_rejects_malformed_outputs(raw: bytes) -> None:
    verdict, obj = shim.classify(raw, {"a": "orig"})
    assert obj is None
    assert verdict in (shim.Verdict.OTHER, shim.Verdict.UNPARSEABLE)


def test_classify_accepts_the_two_stops_and_a_matching_replacement() -> None:
    v, _ = shim.classify(b'{"continue":false,"stopReason":"shape_mismatch"}', None)
    assert v is shim.Verdict.SHAPE_MISMATCH
    v, _ = shim.classify(b'{"continue":false,"stopReason":"internal_error"}', None)
    assert v is shim.Verdict.INTERNAL_ERROR
    ok = b'{"continue":true,"hookSpecificOutput":{"hookEventName":"PostToolUse",' + (
        b'"updatedToolOutput":{"a":"x"}}}'
    )
    v, obj = shim.classify(ok, {"a": "orig"})
    assert v is shim.Verdict.REPLACEMENT and obj is not None
    assert shim.classify(b"not json", None)[0] is shim.Verdict.UNPARSEABLE


# --------------------------------------------------------------------------- S0
def test_s0_production_argv_from_an_unrelated_cwd(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """S0: production argv, the shim's cut-down env, an unrelated cwd; a normal replacement."""
    monkeypatch.chdir(tmp_path)
    m = _marker()
    data = _hook_input(m)
    out = _call(shim.make_redaction_shim(), data)
    verdict, obj = shim.classify(json.dumps(out).encode(), data["tool_response"])
    assert verdict is shim.Verdict.REPLACEMENT and obj is not None
    assert m not in json.dumps(out)


def test_child_env_carries_no_other_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPIRROW_FAKE_TOKEN", "x")
    env = shim.child_env()
    assert "SPIRROW_FAKE_TOKEN" not in env
    assert set(env) <= set(shim._ENV_KEEP)


# --------------------------------------------------------------------------- S3a-S3d
def test_s3a_child_exits_at_import(tmp_path: Path) -> None:
    argv = _script(tmp_path, "s3a.py", "import os\nos._exit(73)\n")
    m = _marker()
    out = _call(shim.make_redaction_shim(argv), _hook_input(m))
    assert out == INTERNAL


@pytest.mark.parametrize(
    "emitted",
    [
        "null",
        "{}",
        '{"continue":"false"}',
        '{"continue":false,"stopReason":"shape_mismatch","extra":1}',
    ],
)
def test_s3b_malformed_values_become_internal_error(tmp_path: Path, emitted: str) -> None:
    src = f"import sys\nsys.stdin.buffer.read()\nsys.stdout.write({emitted!r})\n"
    argv = _script(tmp_path, "s3b.py", src)
    assert _call(shim.make_redaction_shim(argv), _hook_input(_marker())) == INTERNAL


def test_s3c_child_stderr_and_exception_text_never_leave(
    tmp_path: Path, capfd: pytest.CaptureFixture[str]
) -> None:
    m = _marker()
    src = (
        "import sys\n"
        "sys.stdin.buffer.read()\n"
        f"sys.stderr.write({m!r})\nsys.stderr.flush()\n"
        f"raise Exception({m!r})\n"
    )
    argv = _script(tmp_path, "s3c.py", src)
    out = _call(shim.make_redaction_shim(argv), _hook_input(m))
    captured = capfd.readouterr()
    assert out == INTERNAL
    assert captured.err.count(m) == 0
    assert captured.out.count(m) == 0


def test_s3c_shim_own_exception_text_never_leaves(monkeypatch: pytest.MonkeyPatch) -> None:
    m = _marker()

    class Boom(BaseException):
        pass

    async def explode(*_a: Any, **_k: Any) -> None:
        raise Boom(m)

    monkeypatch.setattr(shim, "run_child", explode)
    out = _call(shim.make_redaction_shim(), _hook_input(m))
    assert out == INTERNAL


def _pid_alive(pid: int) -> bool:
    try:
        proc = psutil.Process(pid)
        return bool(proc.is_running() and proc.status() != psutil.STATUS_ZOMBIE)
    except psutil.NoSuchProcess:
        return False


_HANG = (
    "import os, sys, time\n"
    "open(sys.argv[1], 'w').write(str(os.getpid()))\n"
    "while True:\n    time.sleep(1)\n"
)


def test_s3d_child_never_returns(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    argv = [*_script(tmp_path, "s3d.py", _HANG), str(pidfile)]
    t0 = time.monotonic()
    out = _call(shim.make_redaction_shim(argv, timeout_s=3.0), _hook_input(_marker()))
    elapsed = time.monotonic() - t0
    assert out == INTERNAL
    assert elapsed < shim.HOOK_MATCHER_TIMEOUT_S
    assert pidfile.exists()
    assert not _pid_alive(int(pidfile.read_text()))


def test_shim_timeout_is_below_the_hook_matcher_timeout() -> None:
    assert shim.SHIM_TIMEOUT_S < shim.HOOK_MATCHER_TIMEOUT_S


# --------------------------------------------------------------------------- S3e
def test_s3e_shim_import_failure_fails_the_builder(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(sys.modules, "spirrow_mindwire.redaction.shim", None)
    monkeypatch.delitem(sys.modules, "spirrow_mindwire.redaction.hooks", raising=False)
    with pytest.raises(ImportError):
        importlib.import_module("spirrow_mindwire.redaction.hooks")


# --------------------------------------------------------------------------- S3f
def test_s3f_cancel_while_child_runs_reaps_child_and_reraises(tmp_path: Path) -> None:
    pidfile = tmp_path / "pid"
    argv = [*_script(tmp_path, "s3f.py", _HANG), str(pidfile)]
    cb = shim.make_redaction_shim(argv, timeout_s=60.0)
    state: dict[str, Any] = {"returned": False, "cancelled": False}

    async def go() -> None:
        async def call() -> None:
            try:
                await cb(_hook_input(_marker()), "toolu_1", None)
                state["returned"] = True
            except anyio.get_cancelled_exc_class():
                state["cancelled"] = True
                raise

        async with anyio.create_task_group() as tg:
            tg.start_soon(call)
            with anyio.fail_after(30):
                while not (pidfile.exists() and pidfile.read_text()):
                    await anyio.sleep(0.05)
            tg.cancel_scope.cancel()

    anyio.run(go)
    assert pidfile.exists(), "child never started: S3f cannot decide"
    assert state == {"returned": False, "cancelled": True}
    assert not _pid_alive(int(pidfile.read_text()))
    assert os.path.exists(pidfile)
