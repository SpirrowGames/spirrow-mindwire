"""Executor tick (ADR-2026-10-09-23 D11 / D12 / §7 (a) / §7 (c) executor side; unit 4b)."""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from spirrow_mindwire.config import ExecutorLocalConfig
from spirrow_mindwire.executor_pool.executor_port import ClaimGrant, TurnRequest, TurnResult
from spirrow_mindwire.executor_pool.executor_report import (
    OUTSIDE_POOL,
    UNRESOLVABLE,
    ExecutorReport,
    build_report,
    inspect_project,
)
from spirrow_mindwire.executor_pool.executor_tick import (
    ExecutorTick,
    VersionSyncError,
    version_mismatch_reason,
)

NAME = "sg-proof-dev-01"
PROJECT = "spirrow-playproof"


@dataclass
class FakePort:
    requests: list[TurnRequest] = field(default_factory=list)
    claimable: bool = True
    # What the claim answer carries as its token; a sentinel default stands for a good one.
    token: object = "tok-DUMMY-SECRET-0001"
    complete_ok: bool = True
    publish_raises: bool = False
    calls: list[tuple[str, object]] = field(default_factory=list)
    reports: list[ExecutorReport] = field(default_factory=list)
    results: list[TurnResult] = field(default_factory=list)
    heartbeat_ok: bool = True
    heartbeat_raises_once: bool = False
    heartbeat_threads: list[threading.Thread] = field(default_factory=list)

    def publish_report(self, report: ExecutorReport) -> None:
        self.calls.append(("publish_report", report.name))
        if self.publish_raises:
            raise RuntimeError("magickit down")
        self.reports.append(report)

    def report_switch(self, *, executor: str, from_version: str | None, to_version: str) -> None:
        self.calls.append(("report_switch", (executor, from_version, to_version)))

    def next_request(self, executor: str) -> TurnRequest | None:
        self.calls.append(("next_request", executor))
        return self.requests[0] if self.requests else None

    def claim(self, request_id: str, executor: str) -> ClaimGrant | None:
        self.calls.append(("claim", request_id))
        return ClaimGrant(request_id, self.token) if self.claimable else None

    def reject(self, request_id: str, executor: str, reason: str) -> None:
        self.calls.append(("reject", (request_id, reason)))

    def heartbeat(self, request_id: str, executor: str, claim_token: str) -> bool:
        self.calls.append(("heartbeat", (request_id, claim_token)))
        self.heartbeat_threads.append(threading.current_thread())
        if self.heartbeat_raises_once:
            self.heartbeat_raises_once = False
            raise RuntimeError("HB-SENTINEL-TEXT")
        return self.heartbeat_ok

    def complete(self, result: TurnResult, claim_token: str, *, executor: str) -> bool:
        self.calls.append(("complete", (result.request_id, claim_token)))
        self.results.append(result)
        return self.complete_ok

    def names(self) -> list[str]:
        return [c[0] for c in self.calls]


@dataclass
class FakeSync:
    running: str | None = "executor/v1.0.0"
    latest: str | None = "executor/v1.0.0"
    fetch_raises: bool = False
    sync_raises: bool = False
    synced_to: list[str] = field(default_factory=list)

    def running_version(self) -> str | None:
        return self.running

    def latest_tag(self) -> str | None:
        if self.fetch_raises:
            raise VersionSyncError("network")
        return self.latest

    def sync_to(self, tag: str) -> None:
        if self.sync_raises:
            raise VersionSyncError("ff refused")
        self.synced_to.append(tag)


@dataclass
class FakeRunner:
    raises: bool = False
    ran: list[str] = field(default_factory=list)
    #: Called inside run (the heartbeat tests wait there for beats).
    during: Callable[[], None] | None = None

    def run(self, request: TurnRequest, report: ExecutorReport) -> TurnResult:
        self.ran.append(request.request_id)
        if self.during is not None:
            self.during()
        if self.raises:
            raise RuntimeError("boom")
        return TurnResult(request_id=request.request_id, ok=True, body="done")


def _req(tag: str = "executor/v1.0.0", project: str = PROJECT) -> TurnRequest:
    return TurnRequest(
        request_id="r1",
        thread_id="T-x",
        project=project,
        role="implementer",
        tag=tag,
        handoff_msg_id="msg-1",
    )


def _slots(root: Path, repo: str = PROJECT, n: int = 1) -> list[Path]:
    out = []
    for i in range(1, n + 1):
        p = root / repo / f"slot-{i:02d}"
        p.mkdir(parents=True)
        out.append(p)
    return out


def _tick(
    root: Path,
    *,
    port: FakePort,
    sync: FakeSync | None = None,
    runner: FakeRunner | None = None,
    dirty: Collection[Path] = (),
    leased: Mapping[str, Collection[str]] | None = None,
    configured: bool = True,
    accept: bool = True,
    slots_per_repo: int = 1,
    heartbeat_interval_s: float = 3600.0,
) -> ExecutorTick:
    dirty_set = {p.resolve() for p in dirty}
    return ExecutorTick(
        config=ExecutorLocalConfig(name=NAME, projects={PROJECT: PROJECT}) if configured else None,
        slots_root=root,
        slots_per_repo=slots_per_repo,
        port=port,
        sync=sync or FakeSync(),
        runner=runner or FakeRunner(),
        check=lambda p: "dirty_tree" if p.resolve() in dirty_set else None,
        leased=lambda: leased or {},
        clock=lambda: 1000.0,
        accept_requests=accept,
        heartbeat_interval_s=heartbeat_interval_s,
    )


# -- INV-0 -------------------------------------------------------------------------------------


def test_not_configured_does_nothing(tmp_path: Path) -> None:
    port, sync = FakePort(requests=[_req()]), FakeSync(latest="executor/v2.0.0")
    out = _tick(tmp_path, port=port, sync=sync, configured=False).run()
    assert out.status == "not_configured"
    assert port.calls == [] and sync.synced_to == []


# -- §7 (a): the full report every tick ----------------------------------------------------------


def test_report_counts_leased_absent_clean_dirty(tmp_path: Path) -> None:
    s1, _s2, s3 = _slots(tmp_path, n=3)
    rep = inspect_project(
        slots_root=tmp_path,
        project=PROJECT,
        repo=PROJECT,
        slots_per_repo=4,
        leased_slots={s1.name},
        check=lambda p: "dirty_tree" if p == s3 else None,
    )
    assert [s.state for s in rep.slots] == ["leased", "clean", "dirty", "absent"]
    assert (rep.slots_total, rep.leased, rep.free_clean, rep.free_dirty) == (4, 1, 2, 1)
    assert rep.as_clones().clone_dirty is False


def test_all_slots_leased_reports_busy_not_dirty(tmp_path: Path) -> None:
    (s1,) = _slots(tmp_path)
    port = FakePort()
    _tick(tmp_path, port=port, leased={PROJECT: {s1.name}}).run()
    p = port.reports[0].projects[0]
    assert p.as_clones().clone_dirty is False and p.leased == 1


def test_free_slots_zero_while_any_slot_leased(tmp_path: Path) -> None:
    (s1,) = _slots(tmp_path)
    port = FakePort()
    _tick(tmp_path, port=port, leased={PROJECT: {s1.name}}).run()
    _tick(tmp_path, port=port).run()
    assert [r.free_slots for r in port.reports] == [0, 1]


def test_dirty_flag_drops_on_the_next_tick_after_manual_cleanup_without_requests(
    tmp_path: Path,
) -> None:
    (s1,) = _slots(tmp_path)
    port = FakePort()
    _tick(tmp_path, port=port, dirty=[s1]).run()
    _tick(tmp_path, port=port).run()  # operator cleaned the slot by hand; no request came
    flags = [r.projects[0].as_clones().clone_dirty for r in port.reports]
    assert flags == [True, False]
    assert port.reports[1].to_json()["projects"][0]["clone_dirty"] is False


def test_report_published_every_tick_even_with_no_request_and_not_accepting(
    tmp_path: Path,
) -> None:
    _slots(tmp_path)
    port = FakePort(requests=[_req()])
    out = _tick(tmp_path, port=port, accept=False).run()
    assert out.status == "idle"
    assert port.names() == ["publish_report"]


def test_report_carries_no_ledger_fields(tmp_path: Path) -> None:
    _slots(tmp_path)
    port = FakePort()
    _tick(tmp_path, port=port).run()
    keys = set(port.reports[0].to_json())
    assert not keys & {"capabilities", "slots", "wol"}


# -- D11 / D12: following the tag ---------------------------------------------------------------


def test_switch_syncs_reports_history_and_takes_no_request_this_tick(tmp_path: Path) -> None:
    _slots(tmp_path)
    sync = FakeSync(running="executor/v1.0.0", latest="executor/v1.1.0")
    port, runner = FakePort(requests=[_req(tag="executor/v1.1.0")]), FakeRunner()
    out = _tick(tmp_path, port=port, sync=sync, runner=runner).run()
    assert out.status == "switched"
    assert sync.synced_to == ["executor/v1.1.0"]
    assert ("report_switch", (NAME, "executor/v1.0.0", "executor/v1.1.0")) in port.calls
    # The process still runs the old code: it reports that version and takes nothing.
    assert port.reports[0].version == "executor/v1.0.0"
    assert "next_request" not in port.names() and runner.ran == []


@pytest.mark.parametrize(
    ("sync", "needle"),
    [
        (FakeSync(fetch_raises=True), "tag fetch failed"),
        (FakeSync(latest=None), "no executor/v* tag"),
        (FakeSync(latest="executor/v2.0.0", sync_raises=True), "sync to executor/v2.0.0 failed"),
    ],
)
def test_sync_failure_is_reported_alerted_and_takes_no_request(
    tmp_path: Path, sync: FakeSync, needle: str
) -> None:
    _slots(tmp_path)
    port = FakePort(requests=[_req()])
    out = _tick(tmp_path, port=port, sync=sync).run()
    assert out.status == "sync_failed"
    assert port.reports[0].sync_failed is True and needle in (port.reports[0].sync_detail or "")
    assert out.alerts and needle in out.alerts[0]
    # The executor never parks a thread and never touches a request on its own failure.
    assert port.names() == ["publish_report"]


# -- §7 (c) executor side ------------------------------------------------------------------------


def test_old_tag_request_right_after_new_tag_is_rejected_pre_claim(tmp_path: Path) -> None:
    """A new tag was just created and this executor already runs it; a request made for the old
    tag arrives. It is rejected before claiming (a pre-claim failure the Conductor reroutes) and
    nothing parks."""
    _slots(tmp_path)
    sync = FakeSync(running="executor/v1.1.0", latest="executor/v1.1.0")
    port, runner = FakePort(requests=[_req(tag="executor/v1.0.0")]), FakeRunner()
    out = _tick(tmp_path, port=port, sync=sync, runner=runner).run()
    reason = version_mismatch_reason("executor/v1.1.0", "executor/v1.0.0")
    assert out.status == "rejected" and out.detail == reason
    assert reason == "実行機バージョン不一致: 手元 executor/v1.1.0 / 依頼 executor/v1.0.0"
    assert ("reject", ("r1", reason)) in port.calls
    assert "claim" not in port.names() and runner.ran == []


def test_unserved_project_is_rejected_pre_claim(tmp_path: Path) -> None:
    _slots(tmp_path)
    port = FakePort(requests=[_req(project="spirrow-voxelworld")])
    out = _tick(tmp_path, port=port).run()
    assert out.status == "rejected" and "claim" not in port.names()


# -- claim / run / complete ----------------------------------------------------------------------


def test_matching_request_is_claimed_run_and_completed(tmp_path: Path) -> None:
    _slots(tmp_path)
    port, runner = FakePort(requests=[_req()]), FakeRunner()
    out = _tick(tmp_path, port=port, runner=runner).run()
    assert out.status == "ran" and runner.ran == ["r1"]
    assert port.names() == ["publish_report", "next_request", "claim", "complete"]
    assert port.results[0].ok is True


def test_lost_claim_starts_no_turn(tmp_path: Path) -> None:
    """Withdraw won the race: the claim fails and the executor does not start the turn."""
    _slots(tmp_path)
    port, runner = FakePort(requests=[_req()], claimable=False), FakeRunner()
    out = _tick(tmp_path, port=port, runner=runner).run()
    assert out.status == "claim_lost" and runner.ran == []
    assert "complete" not in port.names()


def test_runner_that_raises_sends_no_complete(tmp_path: Path) -> None:
    """Obj-29-1: a run that raised writes no complete; the row stays claimed (Conductor: 10)."""
    _slots(tmp_path)
    port = FakePort(requests=[_req()])
    out = _tick(tmp_path, port=port, runner=FakeRunner(raises=True)).run()
    assert out.status == "run_failed" and out.alerts
    assert "complete" not in port.names() and port.results == []


def test_complete_carries_the_claim_answers_token(tmp_path: Path) -> None:
    _slots(tmp_path)
    port = FakePort(requests=[_req()])
    _tick(tmp_path, port=port).run()
    assert ("complete", ("r1", "tok-DUMMY-SECRET-0001")) in port.calls


@pytest.mark.parametrize("token", [None, "", 0, 1, True, b"tok", ["tok"], {"t": "tok"}])
def test_unusable_claim_token_starts_nothing(tmp_path: Path, token: object) -> None:
    """Obj-33-3: a claim answer whose token is missing, empty or not a ``str`` starts no run and
    sends neither heartbeat nor complete."""
    _slots(tmp_path)
    port, runner = FakePort(requests=[_req()], token=token), FakeRunner()
    out = _tick(tmp_path, port=port, runner=runner).run()
    assert out.status == "claim_token_invalid" and runner.ran == []
    assert port.names() == ["publish_report", "next_request", "claim"]


def test_refused_complete_is_sent_once(tmp_path: Path) -> None:
    """Obj-33-3: a well-formed token whose complete is refused is sent exactly once."""
    _slots(tmp_path)
    port = FakePort(requests=[_req()], complete_ok=False)
    out = _tick(tmp_path, port=port).run()
    assert out.status == "complete_refused"
    assert port.names().count("complete") == 1


def test_token_never_reaches_outcome_or_alerts(tmp_path: Path) -> None:
    _slots(tmp_path)
    for port in (
        FakePort(requests=[_req()]),
        FakePort(requests=[_req()], complete_ok=False),
    ):
        out = _tick(tmp_path, port=port, runner=FakeRunner()).run()
        assert "DUMMY-SECRET" not in repr(out)
    port = FakePort(requests=[_req()])
    out = _tick(tmp_path, port=port, runner=FakeRunner(raises=True)).run()
    assert "DUMMY-SECRET" not in repr(out)


def test_claim_grant_repr_hides_the_token() -> None:
    assert "DUMMY-SECRET" not in repr(ClaimGrant("r1", "tok-DUMMY-SECRET-0001"))


def test_unpublished_report_takes_no_request(tmp_path: Path) -> None:
    _slots(tmp_path)
    port = FakePort(requests=[_req()], publish_raises=True)
    out = _tick(tmp_path, port=port).run()
    assert out.status == "report_failed" and out.alerts
    assert "next_request" not in port.names()


# -- PR #662 gate round 1, Obj-1-2: one turn at a time -------------------------------------------


def test_busy_executor_does_not_claim_a_matching_request(tmp_path: Path) -> None:
    s1, _s2 = _slots(tmp_path, n=2)
    port, runner = FakePort(requests=[_req()]), FakeRunner()
    out = _tick(
        tmp_path, port=port, runner=runner, leased={PROJECT: {s1.name}}, slots_per_repo=2
    ).run()
    assert out.status == "busy" and port.reports[0].free_slots == 0
    assert port.names() == ["publish_report"] and runner.ran == []


# -- PR #662 gate round 1, Obj-1-3: links out of the pool are never inspected ----------------------


def _link(link: Path, target: Path) -> None:
    try:
        link.symlink_to(target, target_is_directory=True)
    except (OSError, NotImplementedError) as exc:  # Windows without symlink privilege
        pytest.skip(f"cannot create a directory symlink here: {exc}")


def _recording_check(seen: list[Path]) -> Callable[[Path], str | None]:
    def check(p: Path) -> str | None:
        seen.append(p)
        return None

    return check


def test_slot_symlink_outside_pool_is_not_inspected(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    personal = tmp_path / "work" / "clone"
    personal.mkdir(parents=True)
    (root / PROJECT).mkdir(parents=True)
    _link(root / PROJECT / "slot-01", personal)
    (root / PROJECT / "slot-02").mkdir()
    seen: list[Path] = []
    rep = inspect_project(
        slots_root=root,
        project=PROJECT,
        repo=PROJECT,
        slots_per_repo=2,
        leased_slots=(),
        check=_recording_check(seen),
    )
    assert [(s.state, s.detail) for s in rep.slots] == [("dirty", OUTSIDE_POOL), ("clean", None)]
    assert seen == [root / PROJECT / "slot-02"]


def test_repo_dir_symlink_outside_pool_is_not_inspected(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    root.mkdir()
    personal = tmp_path / "work"
    (personal / "slot-01").mkdir(parents=True)
    _link(root / PROJECT, personal)
    seen: list[Path] = []
    rep = inspect_project(
        slots_root=root,
        project=PROJECT,
        repo=PROJECT,
        slots_per_repo=2,
        leased_slots=(),
        check=_recording_check(seen),
    )
    # Both slots resolve under the link target — the present one and the absent one alike.
    assert [(s.state, s.detail) for s in rep.slots] == [("dirty", OUTSIDE_POOL)] * 2
    assert seen == [] and rep.free_clean == 0


# -- PR #662 gate round 2, Obj-2-1: a slot that cannot be resolved does not sink the report --------


def test_unresolvable_slot_is_dirty_and_others_still_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "slots"
    for slot in ("slot-01", "slot-02"):
        (root / PROJECT / slot).mkdir(parents=True)
    (root / "other" / "slot-01").mkdir(parents=True)
    bad = root / PROJECT / "slot-01"
    real_resolve = Path.resolve

    for exc in (RuntimeError("Symlink loop"), OSError(40, "Too many levels of symbolic links")):

        def resolve(self: Path, strict: bool = False, _exc: BaseException = exc) -> Path:
            if self == bad:
                raise _exc
            return real_resolve(self, strict)

        monkeypatch.setattr(Path, "resolve", resolve)
        seen: list[Path] = []
        rep = build_report(
            name=NAME,
            now=0.0,
            version="executor/v1",
            slots_root=root,
            projects={PROJECT: PROJECT, "other": "other"},
            slots_per_repo=2,
            leased={},
            check=_recording_check(seen),
            sync_failed=False,
            sync_detail=None,
        )
        by_project = {p.project: [(s.state, s.detail) for s in p.slots] for p in rep.projects}
        assert by_project[PROJECT] == [("dirty", UNRESOLVABLE), ("clean", None)]
        assert by_project["other"] == [("clean", None), ("absent", None)]
        assert bad not in seen


def test_cyclic_slot_symlink_is_dirty_and_others_reported(tmp_path: Path) -> None:
    root = tmp_path / "slots"
    (root / PROJECT).mkdir(parents=True)
    _link(root / PROJECT / "slot-01", root / PROJECT / "slot-01")  # a link to itself
    (root / PROJECT / "slot-02").mkdir()
    seen: list[Path] = []
    rep = inspect_project(
        slots_root=root,
        project=PROJECT,
        repo=PROJECT,
        slots_per_repo=2,
        leased_slots=(),
        check=_recording_check(seen),
    )
    # Depending on platform and Python version the loop either raises from resolve() or resolves
    # to a path that does not exist; neither may become "absent" (a slot to clone into) or crash.
    first, second = rep.slots
    assert first.state == "dirty" and first.detail in (UNRESOLVABLE, OUTSIDE_POOL)
    assert (second.state, second.detail) == ("clean", None)
    assert seen == [root / PROJECT / "slot-02"]


def _wait_for(port: FakePort, n: int) -> Callable[[], None]:
    def during() -> None:
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            if port.names().count("heartbeat") >= n:
                return
            time.sleep(0.005)

    return during


def test_heartbeat_runs_during_the_turn(tmp_path: Path) -> None:
    """Condition 10: heartbeats go from the claiming process while the run is in progress, carry
    the claim's token, and stop before complete is sent."""
    _slots(tmp_path)
    port = FakePort(requests=[_req()])
    runner = FakeRunner(during=_wait_for(port, 2))
    out = _tick(tmp_path, port=port, runner=runner, heartbeat_interval_s=0.01).run()
    assert out.status == "ran"
    beats = [c for c in port.calls if c[0] == "heartbeat"]
    assert len(beats) >= 2
    assert all(c[1] == ("r1", "tok-DUMMY-SECRET-0001") for c in beats)
    names = port.names()
    assert names[-1] == "complete"
    assert "heartbeat" not in names[names.index("complete") :]


def test_refused_heartbeat_is_not_resent(tmp_path: Path) -> None:
    """A refused heartbeat (409 / 422 -> ``False``) is sent once; no further beat follows."""
    _slots(tmp_path)
    port = FakePort(requests=[_req()], heartbeat_ok=False)

    alive_while_running: list[bool] = []

    def during() -> None:
        _wait_for(port, 1)()
        # The worker ends on a refusal; once it has ended no further beat can follow. Liveness
        # is recorded here, before run()'s cleanup stops the worker, so only the worker's own
        # termination can make it False (#741 round 5 advisory).
        for t in port.heartbeat_threads:
            t.join(timeout=5.0)
        alive_while_running.extend(t.is_alive() for t in port.heartbeat_threads)

    runner = FakeRunner(during=during)
    _tick(tmp_path, port=port, runner=runner, heartbeat_interval_s=0.01).run()
    assert port.heartbeat_threads
    assert alive_while_running and not any(alive_while_running)
    assert port.names().count("heartbeat") == 1


def test_no_heartbeat_without_a_usable_token_or_claim(tmp_path: Path) -> None:
    """Obj-33-3: a claim with no usable token, or a lost claim, sends no heartbeat."""
    _slots(tmp_path)
    port = FakePort(requests=[_req()], token="")
    _tick(tmp_path, port=port, heartbeat_interval_s=0.001).run()
    assert "heartbeat" not in port.names()


def test_heartbeat_stops_when_runner_raises_base_exception(tmp_path: Path) -> None:
    """Obj-r1-4: a BaseException from the runner still stops the heartbeat, and propagates."""
    _slots(tmp_path)
    port = FakePort(requests=[_req()])

    def during() -> None:
        _wait_for(port, 1)()
        raise KeyboardInterrupt

    tick = _tick(tmp_path, port=port, runner=FakeRunner(during=during), heartbeat_interval_s=0.01)
    with pytest.raises(KeyboardInterrupt):
        tick.run()
    before = port.names().count("heartbeat")
    assert before >= 1  # the heartbeat was really running before the interruption
    # the tested tick's own worker was joined: no process-wide thread scan, no sleep
    assert port.heartbeat_threads
    assert not any(t.is_alive() for t in port.heartbeat_threads)
    assert port.names().count("heartbeat") == before
    assert "complete" not in port.names()


def test_raising_heartbeat_is_logged_without_text_and_retried(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Obj-r1-7: a raising heartbeat is logged by type only and the next beat is still sent."""
    _slots(tmp_path)
    port = FakePort(requests=[_req()], heartbeat_raises_once=True)
    runner = FakeRunner(during=_wait_for(port, 2))
    with caplog.at_level(logging.ERROR):
        out = _tick(tmp_path, port=port, runner=runner, heartbeat_interval_s=0.01).run()
    assert out.status == "ran"
    assert port.names().count("heartbeat") >= 2
    assert port.names().count("complete") == 1
    assert "HB-SENTINEL-TEXT" not in caplog.text
    assert "RuntimeError" in caplog.text
