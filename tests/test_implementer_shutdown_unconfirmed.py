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
            turn_timeout_seconds=0.05,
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
            turn_timeout_seconds=0.05,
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
            turn_timeout_seconds=60.0,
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
            turn_timeout_seconds=60.0,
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
            turn_timeout_seconds=5.0,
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
            turn_timeout_seconds=5.0,
            on_init=lambda _u: None,
            on_unconfirmed=_raise_unconfirmed,
        )


_CHILD = textwrap.dedent(
    """
    import asyncio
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
            turn_timeout_seconds=0.2,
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
