"""M-9g stage 2: the P5-harness-only CLI killer (scripts/m9g_cli_killer.py).

Thread T-agent-context-redaction-and-post-chokepoint, msg-12129 / msg-12132 and Einstein's go
(Obj-27-1 fix_min). The branch tests use injected OS calls and run everywhere; the two tests
that need the real Windows calls skip elsewhere (CI is Linux; the loop host gate is Windows).
"""

from __future__ import annotations

import asyncio
import importlib.util
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

_PATH = Path(__file__).resolve().parent.parent / "scripts" / "m9g_cli_killer.py"
_spec = importlib.util.spec_from_file_location("m9g_cli_killer", _PATH)
assert _spec is not None and _spec.loader is not None
km: Any = importlib.util.module_from_spec(_spec)
sys.modules["m9g_cli_killer"] = km
_spec.loader.exec_module(km)

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="Windows-only experiment")


class _H(int):
    closed = False


class _Popen(subprocess.Popen):  # type: ignore[type-arg]
    def __init__(self, pid: int, handle: Any, returncode: int | None = None) -> None:
        self._child_created = False
        self.pid = pid
        self._handle = handle
        self.returncode = returncode


class _Ns:
    def __init__(self, **kw: Any) -> None:
        self.__dict__.update(kw)


def _proc(popen: Any) -> Any:
    tr = _Ns(get_extra_info=lambda key: popen if key == "subprocess" else None)
    return _Ns(_process=_Ns(_transport=tr))


class FakeOps:
    def __init__(self, *, pid: int = 4242, exited: bool = False, exit_after: int = 0) -> None:
        self.pid, self.exited, self.exit_after = pid, exited, exit_after
        self.terminated = 0
        self.closed: list[int] = []
        self.polls = 0
        self.fail_terminate = False

    def duplicate(self, handle: int) -> int:
        return 900 + int(handle)

    def pid_of(self, handle: int) -> int:
        return self.pid

    def signaled(self, handle: int) -> bool:
        if self.terminated:
            self.polls += 1
            return self.polls > self.exit_after
        return self.exited

    def terminate(self, handle: int) -> None:
        if self.fail_terminate:
            raise OSError(5, "access denied")
        self.terminated += 1

    def close(self, handle: int) -> None:
        self.closed.append(handle)


class Clock:
    def __init__(self) -> None:
        self.t = 1_000

    def __call__(self) -> int:
        self.t += 1_000
        return self.t


def _captured(ops: FakeOps, **kw: Any) -> Any:
    k = km.CliKiller(ops=ops, platform="win32", now=Clock(), **kw)
    assert k.capture(_proc(_Popen(4242, _H(7))))
    return k


async def _nosleep(_s: float) -> None:
    await asyncio.sleep(0)


# ------------------------------------------------------------------ capture


def test_capture_refuses_outside_windows() -> None:
    k = km.CliKiller(ops=FakeOps(), platform="linux")
    assert not k.capture(_proc(_Popen(4242, _H(7))))
    assert k.established(10**12, True) == (False, "capture:not_windows")


def test_capture_refuses_a_closed_source_handle() -> None:
    h = _H(7)
    h.closed = True
    ops = FakeOps()
    k = km.CliKiller(ops=ops, platform="win32")
    assert not k.capture(_proc(_Popen(4242, h)))
    assert k.capture_fail == "source_closed" and k.dup is None


def test_capture_refuses_a_reaped_process() -> None:
    k = km.CliKiller(ops=FakeOps(), platform="win32")
    assert not k.capture(_proc(_Popen(4242, _H(7), returncode=0)))
    assert k.capture_fail == "reaped"


def test_capture_refuses_a_non_popen() -> None:
    k = km.CliKiller(ops=FakeOps(), platform="win32")
    assert not k.capture(_proc(object()))
    assert k.capture_fail == "no_popen"


def test_capture_identity_mismatch_closes_the_duplicate() -> None:
    ops = FakeOps(pid=5555)
    k = km.CliKiller(ops=ops, platform="win32")
    assert not k.capture(_proc(_Popen(4242, _H(7))))
    assert k.capture_fail == "identity_mismatch"
    assert ops.closed == [907] and k.dup is None


# ------------------------------------------------------------------ intervene branches


def test_established_when_exit_confirmed_before_reraise() -> None:
    ops = FakeOps(exit_after=2)
    k = _captured(ops, sleep=_nosleep)
    asyncio.run(k.intervene())
    assert (k.request, k.confirm, ops.terminated) == ("ok", "ok", 1)
    assert k.established(k.confirm_ns + 1, True) == (True, "ok")
    assert k.established(k.confirm_ns, True) == (False, "confirm_not_before_reraise")
    assert k.established(0, True) == (False, "confirm_not_before_reraise")
    assert k.established(k.confirm_ns + 1, False) == (False, "records_missing")


def test_two_concurrent_callers_share_one_request() -> None:
    ops = FakeOps(exit_after=3)
    gate = asyncio.Event

    async def main() -> None:
        started = gate()

        async def slow(_s: float) -> None:
            started.set()
            await asyncio.sleep(0)

        k = _captured(ops, sleep=slow)
        first = asyncio.create_task(k.intervene())
        await started.wait()  # sync point: the first caller is inside its wait
        await k.intervene()
        await first
        assert k.calls == 2

    asyncio.run(main())
    assert ops.terminated == 1


def test_already_exited_is_not_an_intervention() -> None:
    ops = FakeOps(exited=True)
    k = _captured(ops)
    asyncio.run(k.intervene())
    assert ops.terminated == 0
    assert k.established(10**12, True) == (False, "request:already_exited")


def test_no_handle_is_not_an_intervention() -> None:
    k = km.CliKiller(ops=FakeOps(), platform="win32")
    asyncio.run(k.intervene())
    assert k.request == "no_handle"
    assert k.established(10**12, True)[0] is False


def test_failed_request_is_not_an_intervention() -> None:
    ops = FakeOps()
    ops.fail_terminate = True
    k = _captured(ops)
    asyncio.run(k.intervene())
    assert k.established(10**12, True) == (False, "request:failed")


def test_confirm_timeout_is_not_an_intervention() -> None:
    ops = FakeOps(exit_after=10**9)
    k = _captured(ops, sleep=_nosleep, timeout_s=0.00001)
    asyncio.run(k.intervene())
    assert k.request == "ok"
    assert k.established(10**12, True) == (False, "confirm:timeout")


def test_interrupted_wait_is_not_an_intervention() -> None:
    async def cancelled(_s: float) -> None:
        raise asyncio.CancelledError

    ops = FakeOps(exit_after=10**9)
    k = _captured(ops, sleep=cancelled)
    asyncio.run(k.intervene())
    assert k.established(10**12, True) == (False, "confirm:interrupted")


def test_release_closes_the_duplicate_once() -> None:
    ops = FakeOps()
    k = _captured(ops)
    k.release()
    k.release()
    assert ops.closed == [907]
    asyncio.run(k.intervene())  # after release there is no handle to act on
    assert ops.terminated == 0 and k.request == "no_handle"


# ------------------------------------------------------------------ evaluation (msg-12132 (3))


def test_evaluate_rules() -> None:
    ev = km.EVAL
    assert km.evaluate([(True, 1)] * 20, 20) == ev["supported"]
    assert km.evaluate([(True, 1)] * 19, 20) == ev["undecidable"]
    assert km.evaluate([(True, 1)] * 19 + [(False, 1)], 20) == ev["undecidable"]
    assert km.evaluate([(False, 0)] + [(True, 1)] * 19, 20) == ev["undecidable"]
    assert km.evaluate([(True, 0)] + [(False, 1)] * 19, 20) == ev["not_supported"]


# ------------------------------------------------------------------ Windows premises


@windows_only
def test_windows_capture_duplicates_the_spawned_process() -> None:
    import anyio

    async def main() -> tuple[Any, int | None]:
        proc = await anyio.open_process([sys.executable, "-c", "import time; time.sleep(60)"])
        k = km.CliKiller()
        assert k.capture(proc), k.capture_fail
        assert k.pid == proc.pid
        await k.intervene()
        rc = await proc.wait()
        await proc.aclose()
        return k, rc

    k, rc = asyncio.run(main())
    assert (k.request, k.confirm) == ("ok", "ok")
    assert rc == 1
    k.release()
    assert k.released and k.dup is None


@windows_only
def test_windows_premise_sdk_spawns_through_anyio_open_process() -> None:
    import inspect

    from claude_agent_sdk._internal.transport import subprocess_cli
    from claude_agent_sdk._version import __version__

    assert __version__ == "0.1.77"
    assert "anyio.open_process(" in inspect.getsource(subprocess_cli.SubprocessCLITransport.connect)
