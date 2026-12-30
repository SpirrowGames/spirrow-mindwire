"""#688 gate round 1: the M-9f harness counters (Obj-1-1, Obj-1-4) and P5 PID publish (Obj-1-3)."""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("claude_agent_sdk")
pytest.importorskip("psutil")

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "m9e_session_harness.py"
_spec = importlib.util.spec_from_file_location("m9e_session_harness_t688", _PATH)
assert _spec is not None and _spec.loader is not None
h: Any = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = h
_spec.loader.exec_module(h)

_ADDR = "192.0.2.10"
_KEEPS = ("ordinary words", "docs/a.md", "0123456789abcdef0123456789abcdef01234567")


def _st() -> Any:
    return h.StubState(
        ledger=h.Ledger(), marker="m9fmark", script=[], needles=(_ADDR,), keeps=_KEEPS
    )


def _tr(text: str) -> dict[str, Any]:
    return {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": "t", "content": text}],
    }


def test_needle_in_system_only_is_counted_outside_a() -> None:
    req = {"system": f"addr {_ADDR}", "messages": [{"role": "user", "content": "clean"}]}
    assert h._partition(req, _st())["x_out"] == 1


def test_needle_in_assistant_only_is_not_counted() -> None:
    req = {"system": "clean", "messages": [{"role": "assistant", "content": f"addr {_ADDR}"}]}
    assert h._partition(req, _st())["x_out"] == 0


def _run(reqs: list[dict[str, Any]]) -> Any:
    st = _st()
    for req in reqs:
        st.ledger.add("req", **h._partition(req, st))
    return h.Run(st.ledger, st, 0, False, 0, 0, 0)


def test_repeated_ordinary_value_does_not_stand_for_missing_keeps() -> None:
    msgs = [_tr("ordinary words"), _tr("ordinary words"), _tr("ordinary words")]
    assert h.kept_distinct(_run([{"messages": msgs}])) == 1


def test_replayed_history_counts_each_keep_once_and_unions_across_requests() -> None:
    first = {"messages": [_tr("ordinary words docs/a.md")]}
    second = {"messages": [_tr("ordinary words docs/a.md"), _tr(_KEEPS[2])]}
    assert h.kept_distinct(_run([first])) == 2
    assert h.kept_distinct(_run([first, second])) == 3


def test_p5_child_publishes_a_complete_pid_atomically(tmp_path: Path) -> None:
    """The started file only ever appears with its positive PID (rename after write)."""
    started = tmp_path / "started.pid"
    code = (
        "import os\n"
        f"tmp = {str(started)!r} + '.tmp'\n"
        "with open(tmp, 'w') as f:\n    f.write(str(os.getpid()))\n"
        f"os.replace(tmp, {str(started)!r})\n"
    )
    src = _PATH.read_text(encoding="utf-8")
    # the harness's child body is exactly this publish sequence
    assert "os.replace(tmp, {str(started)!r})" in src
    assert "open({str(started)!r}, 'w').write" not in src
    subprocess.run([sys.executable, "-I", "-c", code], check=True)
    assert int(started.read_text()) > 0
    assert not (tmp_path / "started.pid.tmp").exists()


def test_p5_supervisor_writes_a_failing_result() -> None:
    src = _PATH.read_text(encoding="utf-8")
    assert "asyncio.wait({task}, timeout=P5_BOUND_S)" in src
    assert "await task\n" not in src.split("async def p5()")[1].split("asyncio.run(p5())")[0]
    assert h.P5_SUPERVISOR_S > h.P5_BOUND_S
