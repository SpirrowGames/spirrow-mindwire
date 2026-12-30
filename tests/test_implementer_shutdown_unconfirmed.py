"""Shutdown-unconfirmed exit of the implementer turn drain.

T-implementer-long-job-outlives-turn-budget v6 §2 (msg-11888): when the turn budget fires and
the drain does not honour its cancel inside ``_DRAIN_CANCEL_CONFIRM_S``, the process leaves with
exit 7 through ``os._exit`` — not through the asyncio runner, whose teardown would wait on the
task that ignored its cancel.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any, NoReturn

import pytest
from test_implementer_v12_lifecycle import (
    _OBLIGATIONS,
    _ctx,
    _factory,
    _FakeClient,
    _FakeJobModule,
    _thread_ref,
)

from spirrow_mindwire import loop_runner
from spirrow_mindwire.adapters import implementer as impl
from spirrow_mindwire.adapters._sdk_job_hook import JobState
from spirrow_mindwire.adapters.claude_code_sdk import SdkTurnTimeoutError
from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter
from spirrow_mindwire.conductor.run_budget import RUN_KILL_UNCONFIRMED_EXIT_CODE
from spirrow_mindwire.value_objects import Role


class _UnconfirmedError(Exception):
    pass


def _raise_unconfirmed() -> NoReturn:
    raise _UnconfirmedError


@pytest.mark.anyio
async def test_drain_that_honours_cancel_raises_turn_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _hang(_client: Any, **_kw: Any) -> str:
        await asyncio.sleep(60)
        return "never"

    monkeypatch.setattr(impl, "_drain_reply", _hang)
    with pytest.raises(SdkTurnTimeoutError):
        await impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=time.monotonic() + 0.05,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )


@pytest.mark.anyio
async def test_drain_that_ignores_cancel_calls_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = asyncio.Event()

    async def _stubborn(_client: Any, **_kw: Any) -> str:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        return "late"

    monkeypatch.setattr(impl, "_drain_reply", _stubborn)
    monkeypatch.setattr(impl, "_DRAIN_CANCEL_CONFIRM_S", 0.05)
    with pytest.raises(_UnconfirmedError):
        await impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=time.monotonic() + 0.05,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )
    release.set()
    await asyncio.sleep(0)


@pytest.mark.anyio
async def test_external_cancel_of_stubborn_drain_calls_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #713 Obj-1-1: a cancel of the caller must not orphan a drain that ignores it."""
    release = asyncio.Event()
    started = asyncio.Event()

    async def _stubborn(_client: Any, **_kw: Any) -> str:
        started.set()
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                continue
        return "late"

    monkeypatch.setattr(impl, "_drain_reply", _stubborn)
    monkeypatch.setattr(impl, "_DRAIN_CANCEL_CONFIRM_S", 0.05)
    expired: list[bool] = []
    outer = asyncio.ensure_future(
        impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=time.monotonic() + 60.0,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
            on_expired=lambda: expired.append(True),
        )
    )
    await started.wait()
    outer.cancel()
    with pytest.raises(_UnconfirmedError):
        await outer
    assert expired == [True]
    release.set()
    await asyncio.sleep(0)


@pytest.mark.anyio
async def test_external_cancel_of_cooperative_drain_propagates_after_confirm(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = asyncio.Event()
    inner_done: list[bool] = []

    async def _coop(_client: Any, **_kw: Any) -> str:
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            inner_done.append(True)
        return "never"

    monkeypatch.setattr(impl, "_drain_reply", _coop)
    outer = asyncio.ensure_future(
        impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=time.monotonic() + 60.0,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )
    )
    await started.wait()
    outer.cancel()
    with pytest.raises(asyncio.CancelledError):
        await outer
    assert inner_done == [True]


@pytest.mark.anyio
async def test_drain_result_and_error_pass_through(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _ok(_client: Any, **_kw: Any) -> str:
        return "body"

    monkeypatch.setattr(impl, "_drain_reply", _ok)
    assert (
        await impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=time.monotonic() + 5.0,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )
        == "body"
    )

    async def _boom(_client: Any, **_kw: Any) -> str:
        raise TimeoutError("inner sdk timeout")

    monkeypatch.setattr(impl, "_drain_reply", _boom)
    with pytest.raises(TimeoutError, match="inner sdk timeout"):
        await impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=time.monotonic() + 5.0,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )


@pytest.mark.anyio
async def test_cancel_during_timeout_confirmation_propagates(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #713 Obj-2-1: a caller cancel arriving while the timeout's cancel is being confirmed
    is re-raised as ``CancelledError`` (not swallowed into ``SdkTurnTimeoutError``)."""
    in_cleanup = asyncio.Event()
    finish_cleanup = asyncio.Event()

    async def _slow_cleanup(_client: Any, **_kw: Any) -> str:
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            in_cleanup.set()
            await finish_cleanup.wait()
            raise
        return "never"

    monkeypatch.setattr(impl, "_drain_reply", _slow_cleanup)
    outer = asyncio.ensure_future(
        impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=time.monotonic() + 0.05,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )
    )
    await in_cleanup.wait()
    outer.cancel()
    await asyncio.sleep(0)
    finish_cleanup.set()
    with pytest.raises(asyncio.CancelledError):
        await outer


@pytest.mark.anyio
async def test_cancel_during_confirmation_of_stubborn_task_still_exits_unconfirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Obj-2-1: the unconfirmed hook keeps priority over a remembered caller cancel."""
    in_cleanup = asyncio.Event()
    release = asyncio.Event()

    async def _stubborn(_client: Any, **_kw: Any) -> str:
        while not release.is_set():
            try:
                await release.wait()
            except asyncio.CancelledError:
                in_cleanup.set()
                continue
        return "late"

    monkeypatch.setattr(impl, "_drain_reply", _stubborn)
    monkeypatch.setattr(impl, "_DRAIN_CANCEL_CONFIRM_S", 0.1)
    outer = asyncio.ensure_future(
        impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=time.monotonic() + 0.05,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )
    )
    await in_cleanup.wait()
    outer.cancel()
    with pytest.raises(_UnconfirmedError):
        await outer
    release.set()
    await asyncio.sleep(0)


@pytest.mark.anyio
@pytest.mark.parametrize("allowance", [0.0, -1.0])
async def test_exhausted_allowance_never_starts_work(allowance: float) -> None:
    """PR #713 Obj-2-2: with no time left the factory is never called — no SDK work starts."""
    calls: list[str] = []
    expired: list[bool] = []

    async def _query() -> None:
        calls.append("query body")

    def _factory() -> Any:
        # Synchronous spy (PR #713 Obj-3-3): records the factory call itself, not the body.
        calls.append("factory")
        return _query()

    with pytest.raises(SdkTurnTimeoutError):
        await impl._run_bounded(
            _factory,
            deadline=time.monotonic() + allowance,
            on_unconfirmed=_raise_unconfirmed,
            on_expired=lambda: expired.append(True),
            what="SDK query",
        )
    assert calls == []
    assert expired == [True]


@pytest.mark.anyio
async def test_delayed_first_run_past_deadline_never_starts_work() -> None:
    """PR #713 Obj-3-1: a positive allowance whose task first runs after the deadline (the loop
    was busy with an already queued callback) never calls the factory."""
    calls: list[str] = []
    expired: list[bool] = []

    async def _query() -> None:
        calls.append("query body")

    def _factory() -> Any:
        calls.append("factory")
        return _query()

    # Queued before _run_bounded schedules its task, so it runs first and holds the loop
    # well past the 1 ms allowance.
    asyncio.get_running_loop().call_soon(time.sleep, 0.05)
    with pytest.raises(SdkTurnTimeoutError):
        await impl._run_bounded(
            _factory,
            deadline=time.monotonic() + 0.001,
            on_unconfirmed=_raise_unconfirmed,
            on_expired=lambda: expired.append(True),
            what="SDK query",
        )
    assert calls == []
    assert expired == [True]


@pytest.mark.anyio
async def test_clock_past_deadline_before_call_never_starts_work() -> None:
    """PR #713 Obj-4-1: the caller's absolute deadline is used unchanged. A deadline with 1 ms
    left when the caller read it, then crossed (the thread was held for 20 ms) before the helper
    is called, does not become a fresh 1 ms allowance: the factory is never called."""
    calls: list[str] = []

    def _factory() -> Any:
        calls.append("factory")
        raise AssertionError("factory called after the deadline")

    deadline = time.monotonic() + 0.001
    time.sleep(0.02)  # the clock crosses the deadline before the helper starts
    with pytest.raises(SdkTurnTimeoutError):
        await impl._run_bounded(
            _factory, deadline=deadline, on_unconfirmed=_raise_unconfirmed, what="SDK query"
        )
    with pytest.raises(SdkTurnTimeoutError):
        await impl._drain_reply_bounded(
            object(),  # type: ignore[arg-type]
            deadline=deadline,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )
    assert calls == []


@pytest.mark.anyio
async def test_repair_with_crossed_turn_deadline_never_queries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #713 Obj-4-1 at the repair call site, with controlled clock readings: the first
    reading leaves 1 ms, every later one is 19 ms past the turn deadline (the thread was held
    between two reads). Rebuilding a deadline from the first reading would allow the query; the
    absolute deadline does not, so no repair prompt is sent and the original body is kept."""
    from types import SimpleNamespace

    turn_deadline = 1000.0
    readings = iter([turn_deadline - 0.001])

    def _fake_monotonic() -> float:
        return next(readings, turn_deadline + 0.019)

    # Only the adapter module's clock is scripted; the event loop keeps the real one.
    monkeypatch.setattr(impl, "time", SimpleNamespace(monotonic=_fake_monotonic))
    queries: list[str] = []

    class _SpyClient:
        def query(self, prompt: str) -> Any:
            queries.append(prompt)
            raise AssertionError("repair query sent after the deadline")

    adapter = object.__new__(impl.ImplementerSdkAdapter)
    body = await adapter._repair_control_line(
        SimpleNamespace(client=_SpyClient()),  # type: ignore[arg-type]
        "work done",
        turn_deadline,
        _raise_unconfirmed,
        _raise_unconfirmed,
    )
    assert body == "work done"
    assert queries == []


@pytest.mark.anyio
async def test_work_finishing_after_deadline_is_a_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PR #713 Obj-5-1: work that starts before the deadline but returns after it, without
    yielding (so the loop cannot service the timeout first), is not accepted: the expiry
    callback runs and the caller gets a timeout. Controlled clock: the adapter module's clock
    reads 10 ms before the deadline until the work runs, and 40 ms past it afterwards."""
    from types import SimpleNamespace

    deadline = 1000.0
    now = [deadline - 0.010]
    monkeypatch.setattr(impl, "time", SimpleNamespace(monotonic=lambda: now[0]))
    expired: list[bool] = []
    calls: list[str] = []

    async def _drain() -> str:
        calls.append("drain")
        now[0] = deadline + 0.040  # 50 ms of synchronous work, no yield
        return "late body"

    with pytest.raises(SdkTurnTimeoutError, match="finished after the turn deadline"):
        await impl._run_bounded(
            lambda: _drain(),
            deadline=deadline,
            on_unconfirmed=_raise_unconfirmed,
            on_expired=lambda: expired.append(True),
            what="SDK drain",
        )
    assert calls == ["drain"]
    assert expired == [True]


@pytest.mark.anyio
async def test_in_time_result_kept_when_caller_resumes_late(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Counterpart of the late-completion test: work that returned before the deadline keeps its
    result even when the clock has crossed the deadline by the time the caller resumes."""
    from types import SimpleNamespace

    deadline = 1000.0
    now = [deadline - 0.010]
    monkeypatch.setattr(impl, "time", SimpleNamespace(monotonic=lambda: now[0]))

    crossed: list[float] = []

    def _hold_loop_then_cross() -> None:
        now[0] = deadline + 0.040
        crossed.append(now[0])

    async def _drain() -> str:
        # Scheduled before this coroutine returns, so it runs after the inner task has read the
        # clock and completed, but before the caller (woken by that completion) resumes.
        asyncio.get_running_loop().call_soon(_hold_loop_then_cross)
        return "on-time body"

    result = await impl._run_bounded(
        lambda: _drain(),
        deadline=deadline,
        on_unconfirmed=_raise_unconfirmed,
        what="SDK drain",
    )
    assert crossed == [deadline + 0.040]  # the caller resumed only after the clock crossed
    assert result == "on-time body"


@pytest.mark.anyio
async def test_positive_allowance_starts_work_in_time() -> None:
    """Counterpart of the delayed-start test: an in-time task does call the factory."""
    calls: list[str] = []

    async def _query() -> str:
        calls.append("query body")
        return "ok"

    def _factory() -> Any:
        calls.append("factory")
        return _query()

    result = await impl._run_bounded(
        _factory,
        deadline=time.monotonic() + 5.0,
        on_unconfirmed=_raise_unconfirmed,
        what="SDK query",
    )
    assert result == "ok"
    assert calls == ["factory", "query body"]


@pytest.mark.anyio
@pytest.mark.parametrize("path", ["timeout", "caller_cancel"])
async def test_raising_on_expired_still_cancels_and_confirms(path: str) -> None:
    """PR #713 Obj-2-3: an ``on_expired`` that raises does not keep the task from being
    cancelled and confirmed, on both expiry paths."""
    started = asyncio.Event()
    inner_done: list[bool] = []

    async def _work() -> str:
        started.set()
        try:
            await asyncio.sleep(60)
        finally:
            inner_done.append(True)
        return "never"

    def _boom() -> None:
        raise RuntimeError("logging handler raised")

    outer = asyncio.ensure_future(
        impl._run_bounded(
            lambda: _work(),
            deadline=time.monotonic() + (0.05 if path == "timeout" else 60.0),
            on_unconfirmed=_raise_unconfirmed,
            on_expired=_boom,
        )
    )
    if path == "timeout":
        with pytest.raises(SdkTurnTimeoutError):
            await outer
    else:
        await started.wait()
        outer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await outer
    assert inner_done == [True]


_CHILD = textwrap.dedent(
    """
    import asyncio
    import time
    from typing import Any

    from spirrow_mindwire.adapters import implementer as impl

    async def _stubborn(_client: Any, **_kw: Any) -> str:
        while True:
            try:
                await asyncio.sleep(60)
            except asyncio.CancelledError:
                continue

    impl._drain_reply = _stubborn
    impl._DRAIN_CANCEL_CONFIRM_S = 0.2

    async def main() -> None:
        await impl._drain_reply_bounded(
            object(),
            deadline=time.monotonic() + 0.2,
            on_init=lambda _u: None,
            on_unconfirmed=lambda: impl._exit_shutdown_unconfirmed("drain", None),
        )

    asyncio.run(main())
    print("runner returned")
    """
)


def test_drain_ignoring_cancel_exits_7_under_real_runner() -> None:
    """Real ``asyncio.run`` with a task that ignores its cancel still ends, with exit 7."""
    proc = subprocess.run(
        [sys.executable, "-c", _CHILD],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert proc.returncode == RUN_KILL_UNCONFIRMED_EXIT_CODE
    assert (
        "conductor stopped: reason=adapter_error error_code=adapter.shutdown_unconfirmed "
        "unconfirmed=drain" in proc.stdout
    )
    assert "runner returned" not in proc.stdout


# --------------------------------------------------------------------------- #
# Second entry: the Job's process count does not confirm 0 at halt
# --------------------------------------------------------------------------- #


class _JobAnswering(_FakeJobModule):
    def __init__(self, answer: Any) -> None:
        super().__init__()
        self.answer = answer
        self.timeouts: list[Any] = []

    def terminate_and_confirm_exit(self, state: JobState, **kw: Any) -> Any:
        self.timeouts.append(kw.get("timeout_s"))
        return self.answer


def _halting_adapter(
    tmp_path: Path, job: _FakeJobModule, *, exit_on_unconfirmed_job: bool
) -> tuple[ImplementerSdkAdapter, list[str]]:
    calls: list[str] = []

    def _hook(what: str, _state: JobState | None) -> NoReturn:
        calls.append(what)
        raise _UnconfirmedError(what)

    adapter = ImplementerSdkAdapter(
        cwd=tmp_path,
        obligations=_OBLIGATIONS,
        inference_base_url="http://lx",
        client_factory=_factory([], _FakeClient(responses=[])),
        job_module=job,
        on_shutdown_unconfirmed=_hook,
        exit_on_unconfirmed_job=exit_on_unconfirmed_job,
    )
    return adapter, calls


@pytest.mark.anyio
async def test_halt_with_unconfirmed_job_calls_unconfirmed_hook(tmp_path: Path) -> None:
    """Job-only entry: the drain is not involved, the Job count never reads 0 -> exit hook."""
    job = _JobAnswering(False)
    adapter, calls = _halting_adapter(tmp_path, job, exit_on_unconfirmed_job=True)
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    with pytest.raises(_UnconfirmedError):
        await adapter.halt(handle)
    assert calls == ["job"]
    assert job.timeouts == [impl._JOB_EXIT_CONFIRM_S]


@pytest.mark.anyio
async def test_halt_with_confirmed_job_does_not_exit(tmp_path: Path) -> None:
    adapter, calls = _halting_adapter(tmp_path, _JobAnswering(True), exit_on_unconfirmed_job=True)
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    await adapter.halt(handle)
    assert calls == []
    assert (await adapter.health(handle)).exit_confirmed is True


@pytest.mark.anyio
async def test_unconfirmed_job_without_opt_in_only_reports(tmp_path: Path) -> None:
    adapter, calls = _halting_adapter(tmp_path, _JobAnswering(False), exit_on_unconfirmed_job=False)
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    await adapter.halt(handle)
    assert calls == []
    assert (await adapter.health(handle)).exit_confirmed is False


def test_production_wiring_opts_in() -> None:
    src = Path(loop_runner.__file__).read_text(encoding="utf-8")
    assert "exit_on_unconfirmed_job=True" in src
