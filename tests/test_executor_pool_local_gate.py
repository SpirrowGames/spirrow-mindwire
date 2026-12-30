"""The executor selector on the local dispatch path (ADR-2026-10-09-23 §7 (d), unit 4a-2)."""

from __future__ import annotations

import socket
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import loop_runner
from spirrow_mindwire.clone_guard import CloneGuard, DirtyCloneError
from spirrow_mindwire.config import ExecutorConfig, ExecutorPoolConfig, MindwireSettings
from spirrow_mindwire.dispatcher.core import Dispatcher
from spirrow_mindwire.dispatcher.registry import InMemoryAdapterRegistry
from spirrow_mindwire.executor_pool import (
    Dispatch,
    ExecutorStateStore,
    Park,
    ThreadExecState,
    Wait,
    build_ledger,
)
from spirrow_mindwire.executor_pool.local_gate import (
    ExecutorNotSelectedError,
    LocalExecutorGate,
    requires_override,
)
from spirrow_mindwire.ports import SpawnContext
from spirrow_mindwire.spec_pin import SpecPinWriter
from spirrow_mindwire.ulid_util import new_ulid
from spirrow_mindwire.value_objects import (
    Capability,
    ChatroomEvent,
    EventType,
    HealthStatus,
    NewMessagePayload,
    Role,
    SessionHandle,
    SessionState,
    ThreadRef,
)

_TS = datetime(2026, 12, 6, tzinfo=UTC)
_HOST = "sg-tomtebo-01"
_POOL = ExecutorPoolConfig(
    liveness_ttl_s=60, offline_park_after_s=600, version_match_park_after_s=600
)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    r = tmp_path / "clone"
    r.mkdir()
    _git(r, "init", "-q", "-b", "main")
    _git(r, "config", "user.email", "t@example.invalid")
    _git(r, "config", "user.name", "t")
    _git(r, "config", "commit.gpgsign", "false")
    (r / ".gitignore").write_text(".mindwire/\n", encoding="utf-8")
    (r / "a.txt").write_text("a\n", encoding="utf-8")
    _git(r, "add", ".")
    _git(r, "commit", "-q", "-m", "init")
    return r


class _Adapter:
    adapter_id = "fake"
    capabilities = frozenset(
        {
            Capability.READ_THREAD,
            Capability.POST_REPLY,
            Capability.EXECUTE_CODE,
            Capability.NAYSAYER_QUALIFIED,
        }
    )

    def __init__(self) -> None:
        self.delivered = 0

    async def spawn(self, thread_ref: ThreadRef, role: Role, ctx: SpawnContext) -> SessionHandle:
        return SessionHandle(
            session_id=new_ulid(),
            instance_id=ctx.own_instance_id,
            adapter_id=self.adapter_id,
            thread_ref=thread_ref,
            role=role,
            started_at=_TS,
        )

    async def deliver_event(self, handle: SessionHandle, event: ChatroomEvent) -> None:
        self.delivered += 1

    async def halt(self, handle: SessionHandle, *, grace: timedelta = timedelta(seconds=5)) -> None:
        return None

    async def health(self, handle: SessionHandle) -> HealthStatus:
        return HealthStatus(state=SessionState.IDLE, last_active_at=_TS, error=None, details={})


class _CountingGateway:
    """The dispatcher's only Magickit surface; every call is counted."""

    def __init__(self) -> None:
        self.calls = 0

    def __getattr__(self, name: str) -> Any:
        async def _call(*a: Any, **kw: Any) -> str:
            self.calls += 1
            return "m"

        return _call


def _thread() -> ThreadRef:
    return ThreadRef(project_id="p", thread_id="T-x", chatroom_uri="mc://t")


def _event(event_id: str, body: str = "hi") -> ChatroomEvent:
    return ChatroomEvent(
        event_id=event_id,
        event_type=EventType.NEW_MESSAGE,
        thread_ref=_thread(),
        occurred_at=_TS,
        payload=NewMessagePayload(msg_id="m1", author="Bohr", body=body, parent_msg_id=None),
    )


def _dispatcher(repo: Path, adapter: _Adapter, gate: LocalExecutorGate, gw: Any) -> Dispatcher:
    reg = InMemoryAdapterRegistry()
    reg.register(adapter)
    return Dispatcher(
        registry=reg,
        gateway=gw,
        spec_pin_writer=SpecPinWriter(pin_target_dir=repo),
        clone_guard=CloneGuard(repo),
        executor_gate=gate,
    )


def _implicit_gate(state_dir: Path) -> LocalExecutorGate:
    return LocalExecutorGate(
        build_ledger({}, hostname=_HOST, sweep_projects=["p"]),
        pool=ExecutorPoolConfig(),
        state_store=ExecutorStateStore(state_dir),
    )


def _explicit_gate(state_dir: Path, caps: tuple[str, ...]) -> LocalExecutorGate:
    return LocalExecutorGate(
        build_ledger(
            {_HOST: ExecutorConfig(capabilities=caps, projects=("p",))},
            hostname=_HOST,
            sweep_projects=["p"],
        ),
        pool=_POOL,
        state_store=ExecutorStateStore(state_dir),
        clock=lambda: 1000.0,
    )


# --------------------------------------------------------------------------- requires (D2)


def test_requires_override_parsing() -> None:
    assert requires_override("no line here") is None
    assert requires_override("text\nREQUIRES: ue\n") == frozenset({"ue"})
    assert requires_override("REQUIRES: UE, gpu  build") == frozenset({"ue", "gpu", "build"})
    assert requires_override("REQUIRES: ue\nREQUIRES: none") == frozenset()
    assert requires_override("REQUIRES:") == frozenset()
    # Not at column 0 (quoted / indented) is not an override.
    assert requires_override("> REQUIRES: ue\n  REQUIRES: ue") is None


def test_requires_override_parses_crlf_and_cr() -> None:
    """A CRLF (or bare CR) line ending must not drop the directive (PR #659 round-1 finding)."""
    assert requires_override("handoff\r\nREQUIRES: ue\r\n") == frozenset({"ue"})
    assert requires_override("handoff\r\nREQUIRES: ue, gpu \r\nmore\r\n") == frozenset(
        {"ue", "gpu"}
    )
    assert requires_override("handoff\rREQUIRES: ue\r") == frozenset({"ue"})
    assert requires_override("REQUIRES: ue\r\nREQUIRES: none\r\n") == frozenset()
    assert requires_override("text\r\n  REQUIRES: ue\r\n") is None


# --------------------------------------------------------------------------- INV-0 (§7 (d))


@pytest.mark.anyio
@pytest.mark.parametrize("role", [Role.PROPOSER, Role.IMPLEMENTER, Role.NAYSAYER])
@pytest.mark.parametrize("body", ["hi", "handoff\nREQUIRES: ue\n"])
async def test_inv0_dispatch_runs_same_tick_without_magickit(
    repo: Path, tmp_path: Path, role: Role, body: str
) -> None:
    """No [executors]: every role, with or without a ``requires``, is delivered in the same
    ``dispatch`` call, no Magickit call is made on the way, and no state file is written."""
    adapter = _Adapter()
    gw = _CountingGateway()
    state_dir = tmp_path / "state"
    disp = _dispatcher(repo, adapter, _implicit_gate(state_dir), gw)
    handle = await disp.spawn_instance(_thread(), role, f"{role.value}-1")
    await disp.dispatch(handle, _event(f"e-{role.value}", body))
    assert adapter.delivered == 1
    assert gw.calls == 0
    assert not state_dir.exists()


@pytest.mark.anyio
async def test_dirty_clone_is_refused_by_the_guard_before_the_gate(
    repo: Path, tmp_path: Path
) -> None:
    (repo / "a.txt").write_text("changed\n", encoding="utf-8")
    adapter = _Adapter()
    disp = _dispatcher(repo, adapter, _explicit_gate(tmp_path / "s", ()), _CountingGateway())
    handle = await disp.spawn_instance(_thread(), Role.IMPLEMENTER, "implementer-1")
    with pytest.raises(DirtyCloneError):
        await disp.dispatch(handle, _event("e1", "REQUIRES: ue"))
    assert adapter.delivered == 0
    assert not (tmp_path / "s").exists()  # the gate was never asked


# --------------------------------------------------------------------------- explicit local ledger


@pytest.mark.anyio
async def test_unsatisfied_requires_is_refused_before_pin_and_delivery(
    repo: Path, tmp_path: Path
) -> None:
    adapter = _Adapter()
    disp = _dispatcher(
        repo, adapter, _explicit_gate(tmp_path / "s", ("build",)), _CountingGateway()
    )
    handle = await disp.spawn_instance(_thread(), Role.IMPLEMENTER, "implementer-1")
    with pytest.raises(ExecutorNotSelectedError) as ei:
        await disp.dispatch(handle, _event("e1", "REQUIRES: ue"))
    assert isinstance(ei.value.outcome, Park)
    assert ei.value.outcome.code == "executor.no_capable"
    assert adapter.delivered == 0
    assert not (repo / ".mindwire" / "pin").exists()


@pytest.mark.anyio
async def test_unsatisfied_crlf_requires_is_refused_before_pin_and_delivery(
    repo: Path, tmp_path: Path
) -> None:
    """The gate's CRLF case: an explicit local row without ``ue`` must not get the turn."""
    adapter = _Adapter()
    disp = _dispatcher(
        repo, adapter, _explicit_gate(tmp_path / "s", ("build",)), _CountingGateway()
    )
    handle = await disp.spawn_instance(_thread(), Role.IMPLEMENTER, "implementer-1")
    with pytest.raises(ExecutorNotSelectedError) as ei:
        await disp.dispatch(handle, _event("e1", "handoff\r\nREQUIRES: ue\r\n"))
    assert isinstance(ei.value.outcome, Park)
    assert ei.value.outcome.code == "executor.no_capable"
    assert adapter.delivered == 0
    assert not (repo / ".mindwire" / "pin").exists()


@pytest.mark.anyio
async def test_satisfied_requires_dispatches_and_records_last_executor(
    repo: Path, tmp_path: Path
) -> None:
    adapter = _Adapter()
    store_dir = tmp_path / "s"
    disp = _dispatcher(repo, adapter, _explicit_gate(store_dir, ("ue",)), _CountingGateway())
    handle = await disp.spawn_instance(_thread(), Role.IMPLEMENTER, "implementer-1")
    await disp.dispatch(handle, _event("e1", "REQUIRES: ue"))
    assert adapter.delivered == 1
    assert ExecutorStateStore(store_dir).load()["T-x"].last_executor == _HOST


def test_gate_needs_the_clone_guard() -> None:
    with pytest.raises(ValueError, match="clone_guard"):
        Dispatcher(
            registry=InMemoryAdapterRegistry(),
            gateway=_CountingGateway(),
            executor_gate=_implicit_gate(Path("unused")),
        )


# --------------------------------------------------------------------------- composition root


def _build(settings: MindwireSettings, monkeypatch: pytest.MonkeyPatch) -> Dispatcher:
    monkeypatch.setattr(loop_runner, "build_registry", lambda **_kw: InMemoryAdapterRegistry())
    _mcp, _reg, disp = loop_runner._build_dispatcher(
        settings,
        mcp=object(),  # type: ignore[arg-type]
        proposer=_Adapter(),
        implementer=_Adapter(),
        naysayer=_Adapter(),
    )
    return disp


def test_composition_root_injects_the_implicit_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = MindwireSettings()
    settings.loop.repo_dir = tmp_path
    gate = _build(settings, monkeypatch)._executor_gate
    assert isinstance(gate, LocalExecutorGate)
    assert gate.ledger.implicit
    (only,) = gate.ledger.executors
    assert only.name == socket.gethostname()


def test_composition_root_stops_on_a_ledger_that_must_not_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings = MindwireSettings(
        executors={"not-this-machine": ExecutorConfig(projects=(settings_project(),))},
        executor_pool=_POOL,
    )
    settings.loop.repo_dir = tmp_path
    with pytest.raises(SystemExit, match="executors"):
        _build(settings, monkeypatch)


def settings_project() -> str:
    return MindwireSettings().loop.project


# --------------------------------------------------------------------------- remote rows (4c-2)

_REMOTE = "sg-proof-dev-01"
_TAG = "executor/v1.2.0"


def _remote_row(now: float, **over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "executor": _REMOTE,
        "reported_at": datetime.fromtimestamp(now, UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "awake": True,
        "version": _TAG,
        "free_slots": 1,
        "clones": {"p": {"clone_dirty": False}},
        "sync_failure": None,
    }
    row.update(over)
    return row


class _Reports:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.asked: list[float] = []

    def __call__(self, max_age_s: float) -> list[dict[str, Any]]:
        self.asked.append(max_age_s)
        return list(self.rows)


def _remote_gate(
    state_dir: Path, reports: _Reports, *, want_version: str | None = _TAG
) -> LocalExecutorGate:
    return LocalExecutorGate(
        build_ledger(
            {
                _HOST: ExecutorConfig(projects=("p",)),
                _REMOTE: ExecutorConfig(transport="remote", capabilities=("ue",), projects=("p",)),
            },
            hostname=_HOST,
            sweep_projects=["p"],
        ),
        pool=_POOL,
        state_store=ExecutorStateStore(state_dir),
        clock=lambda: 1000.0,
        reports=reports,
        want_version=want_version,
    )


@pytest.mark.anyio
async def test_remote_selection_is_refused_without_a_request(repo: Path, tmp_path: Path) -> None:
    """4c-2 creates no remote request: a turn only the remote can take is refused before the pin
    write and delivery, no chatroom call is made, and ``last_executor`` is not the remote."""
    store_dir = tmp_path / "s"
    ExecutorStateStore(store_dir).save({"T-x": ThreadExecState(last_executor=_HOST)})
    reports = _Reports([_remote_row(990.0)])
    adapter = _Adapter()
    gw = _CountingGateway()
    disp = _dispatcher(repo, adapter, _remote_gate(store_dir, reports), gw)
    handle = await disp.spawn_instance(_thread(), Role.IMPLEMENTER, "implementer-1")
    with pytest.raises(ExecutorNotSelectedError) as ei:
        await disp.dispatch(handle, _event("e1", "REQUIRES: ue"))
    outcome = ei.value.outcome
    assert isinstance(outcome, Dispatch) and outcome.executor.name == _REMOTE
    assert adapter.delivered == 0 and gw.calls == 0
    assert not (repo / ".mindwire" / "pin").exists()
    assert reports.asked == [60]
    assert ExecutorStateStore(store_dir).load()["T-x"].last_executor == _HOST


def test_local_only_role_still_runs_with_remote_rows(tmp_path: Path) -> None:
    reports = _Reports([_remote_row(990.0)])
    decision = _remote_gate(tmp_path / "s", reports).select(
        thread_id="T-x", project="p", role="proposer", body="hi"
    )
    assert decision.dispatch.executor.name == _HOST
    # A role that can never run remotely reads no report: Magickit is not asked at all.
    assert reports.asked == []


def test_without_a_conductor_tag_remote_waits_disabled(tmp_path: Path) -> None:
    gate = _remote_gate(tmp_path / "s", _Reports([_remote_row(990.0)]), want_version=None)
    with pytest.raises(ExecutorNotSelectedError) as ei:
        gate.select(thread_id="T-x", project="p", role="implementer", body="REQUIRES: ue")
    assert isinstance(ei.value.outcome, Wait) and ei.value.outcome.reason == "remote_disabled"
    assert ExecutorStateStore(tmp_path / "s").load()["T-x"].offline_since == 1000.0


def test_no_report_runs_the_offline_timer(tmp_path: Path) -> None:
    gate = _remote_gate(tmp_path / "s", _Reports([]))
    with pytest.raises(ExecutorNotSelectedError) as ei:
        gate.select(thread_id="T-x", project="p", role="implementer", body="REQUIRES: ue")
    assert isinstance(ei.value.outcome, Wait) and ei.value.outcome.reason == "offline"
    assert ExecutorStateStore(tmp_path / "s").load()["T-x"].offline_since == 1000.0


def test_other_version_runs_the_no_match_timer(tmp_path: Path) -> None:
    gate = _remote_gate(tmp_path / "s", _Reports([_remote_row(990.0, version="executor/v1.1.0")]))
    with pytest.raises(ExecutorNotSelectedError) as ei:
        gate.select(thread_id="T-x", project="p", role="implementer", body="REQUIRES: ue")
    assert isinstance(ei.value.outcome, Wait) and ei.value.outcome.reason == "no_version_match"
    assert ExecutorStateStore(tmp_path / "s").load()["T-x"].no_match_since == 1000.0


def test_remote_ledger_needs_a_report_source(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="report source"):
        LocalExecutorGate(
            build_ledger(
                {
                    _HOST: ExecutorConfig(projects=("p",)),
                    _REMOTE: ExecutorConfig(transport="remote", projects=("p",)),
                },
                hostname=_HOST,
                sweep_projects=["p"],
            ),
            pool=_POOL,
            state_store=ExecutorStateStore(tmp_path),
        )


def test_local_only_ledger_reads_no_report_and_no_tag(tmp_path: Path) -> None:
    def _boom(*_a: Any) -> Any:
        raise AssertionError("no Magickit read / git without remote rows")

    gate = LocalExecutorGate.from_settings(
        {_HOST: ExecutorConfig(projects=("p",))},
        _POOL,
        hostname=_HOST,
        sweep_projects=["p"],
        state_store=ExecutorStateStore(tmp_path),
        reports=_boom,
        want_version=_boom,
    )
    gate.select(thread_id="T-x", project="p", role="implementer", body="hi")


def test_composition_root_wires_reports_and_tag_for_remote_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(loop_runner, "_conductor_tag", lambda: _TAG)
    host = socket.gethostname()
    project = settings_project()
    settings = MindwireSettings(
        executors={
            host: ExecutorConfig(projects=(project,)),
            _REMOTE: ExecutorConfig(transport="remote", projects=(project,)),
        },
        executor_pool=ExecutorPoolConfig(
            liveness_ttl_s=60,
            offline_park_after_s=600,
            version_match_park_after_s=600,
            magickit_url="http://mk:8000",
            executor_recover=True,
        ),
    )
    settings.loop.repo_dir = tmp_path
    gate = _build(settings, monkeypatch)._executor_gate
    assert isinstance(gate, LocalExecutorGate)
    assert gate._want_version == _TAG
    assert gate._reports is not None
