"""The implementer adapter's two PR-A parts.

Thread: T-duplicate-dispatch-onto-one-thread-has-no-detector (PR-A).

* ``SpawnContext.cc_session_uuid`` reaches the CLI as ``ClaudeAgentOptions.session_id`` (design
  v6; the real-CLI match was measured in msg-10355), and a non-UUID is refused before spawn.
* ``halt`` records the Job's exit evidence and ``health`` reports it as ``exit_confirmed``
  (design v8): ``True`` only when the job module confirmed a count of 0. ``HALTED`` alone is not
  enough, and the Job handle is closed whatever the evidence was.

The real-Job behaviour of the evidence itself is in ``tests/test_job_exit_evidence.py``.
"""

from __future__ import annotations

import uuid
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from test_implementer_v12_lifecycle import (
    _adapter,
    _ctx,
    _FakeClient,
    _FakeJobModule,
    _thread_ref,
)

from spirrow_mindwire.adapters._sdk_job_hook import JobState
from spirrow_mindwire.adapters.implementer import ImplementerSdkSpawnError
from spirrow_mindwire.value_objects import Role, SessionState


class _EvidenceJobModule(_FakeJobModule):
    """``_FakeJobModule`` plus the evidence call; records that it ran before the close."""

    def __init__(self, answer: Any) -> None:
        super().__init__()
        self.answer = answer
        self.order: list[str] = []

    def terminate_and_confirm_exit(self, state: JobState, **_kw: Any) -> Any:
        self.order.append("confirm" if state.handle is not None else "confirm-on-closed")
        if isinstance(self.answer, BaseException):
            raise self.answer
        return self.answer

    def close_handle(self, state: JobState) -> None:
        self.order.append("close")
        super().close_handle(state)


def _capturing_adapter(tmp_path: Path, job: _FakeJobModule) -> tuple[Any, list[Any]]:
    adapter, _ = _adapter(tmp_path, client=_FakeClient(responses=[]), job_module=job)
    seen: list[Any] = []
    real_build = adapter._build_client

    def build(options: Any) -> Any:
        seen.append(options)
        return real_build(options)

    adapter._build_client = build  # type: ignore[method-assign]
    return adapter, seen


@pytest.mark.anyio
async def test_chosen_uuid_becomes_the_cli_session_id(tmp_path: Path) -> None:
    adapter, seen = _capturing_adapter(tmp_path, _FakeJobModule())
    chosen = str(uuid.uuid4())
    await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, replace(_ctx([]), cc_session_uuid=chosen))
    assert seen[0].session_id == chosen


@pytest.mark.anyio
async def test_no_chosen_uuid_leaves_the_cli_to_pick(tmp_path: Path) -> None:
    adapter, seen = _capturing_adapter(tmp_path, _FakeJobModule())
    await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    assert seen[0].session_id is None


@pytest.mark.anyio
async def test_non_uuid_is_refused_before_any_process(tmp_path: Path) -> None:
    job = _FakeJobModule()
    adapter, seen = _capturing_adapter(tmp_path, job)
    with pytest.raises(ImplementerSdkSpawnError, match="not a UUID"):
        await adapter.spawn(
            _thread_ref(), Role.IMPLEMENTER, replace(_ctx([]), cc_session_uuid="not-a-uuid")
        )
    assert seen == []
    assert job.create_calls == []


@pytest.mark.anyio
async def test_exit_confirmed_is_none_before_halt(tmp_path: Path) -> None:
    adapter, _ = _capturing_adapter(tmp_path, _EvidenceJobModule(True))
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    assert (await adapter.health(handle)).exit_confirmed is None


@pytest.mark.anyio
async def test_confirmed_exit_is_reported_and_read_before_close(tmp_path: Path) -> None:
    job = _EvidenceJobModule(True)
    adapter, _ = _capturing_adapter(tmp_path, job)
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    await adapter.halt(handle)
    health = await adapter.health(handle)
    assert health.state is SessionState.HALTED
    assert health.exit_confirmed is True
    assert job.order == ["confirm", "close"]


@pytest.mark.anyio
@pytest.mark.parametrize("answer", [False, None, 1, RuntimeError("query failed")])
async def test_anything_but_true_is_no_evidence_and_still_closes(
    tmp_path: Path, answer: Any
) -> None:
    job = _EvidenceJobModule(answer)
    adapter, _ = _capturing_adapter(tmp_path, job)
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    await adapter.halt(handle)
    health = await adapter.health(handle)
    assert health.state is SessionState.HALTED  # HALTED, yet no exit evidence
    assert health.exit_confirmed is False
    assert job.order == ["confirm", "close"]


@pytest.mark.anyio
async def test_job_module_without_the_call_is_no_evidence(tmp_path: Path) -> None:
    job = _FakeJobModule()  # has no terminate_and_confirm_exit
    adapter, _ = _capturing_adapter(tmp_path, job)
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    await adapter.halt(handle)
    assert (await adapter.health(handle)).exit_confirmed is False
    assert len(job.close_calls) == 1


@pytest.mark.anyio
async def test_no_job_object_is_no_evidence(tmp_path: Path) -> None:
    job = _FakeJobModule(create_raises=True)  # POSIX: no Job
    adapter, _ = _capturing_adapter(tmp_path, job)
    handle = await adapter.spawn(_thread_ref(), Role.IMPLEMENTER, _ctx([]))
    await adapter.halt(handle)
    assert (await adapter.health(handle)).exit_confirmed is False
