"""D-16c: the cold-start tick and the timing values.

Spec: T-stalled-pr-has-no-detector msg-5744 §1/§3 (A1, A3, C1, C2, C4), msg-5746 §2 (A4')
and the msg-5747 advisory (the fetch window must fit one fetch). The owed remedy-marker
fetches (A2', A5) were removed with the marker (T-unified-stop-watchdog msg-10651).
"""

from __future__ import annotations

import asyncio
import importlib.util
import io
import json
import re
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.stall_ledger import timing
from spirrow_mindwire.stall_ledger.adapters import (
    ADAPTER_FORMAT_VERSION,
    MotionEvent,
    QuarantineFileAdapter,
    SourceResult,
    UnitObservation,
)
from spirrow_mindwire.stall_ledger.classifier import ClassifierInput
from spirrow_mindwire.stall_ledger.driver import TickOutcome, TickPaths, run_tick
from spirrow_mindwire.stall_ledger.heartbeat import FetchOutcome, SourceReport
from spirrow_mindwire.stall_ledger.model import Unit, UnitKind

REPO = Path(__file__).resolve().parents[1]
DAY1 = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
N = timedelta(hours=12)
REVIEW_AT = DAY1 + timedelta(hours=1)
NOW = DAY1 + timedelta(days=2)


class FakeClock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        return self.t


@dataclass
class Source:
    """One PR source. ``units``: identifier -> (motion, needs_actor)."""

    clock: FakeClock
    name: str = "fake"
    units: dict[str, tuple[tuple[MotionEvent, ...], bool]] = field(default_factory=dict)
    complete: bool = True
    listing_seconds: float = 0.0

    def scope(self, unit: Unit) -> bool:
        return unit.kind == UnitKind.PR

    async def fetch(self) -> SourceResult:
        self.clock.t += self.listing_seconds
        obs = tuple(
            UnitObservation(
                unit=Unit(UnitKind.PR, ident),
                needs_actor=needs,
                n=N,
                classifier_input=ClassifierInput(),
                motion=motion,
                baseline_at=DAY1,
            )
            for ident, (motion, needs) in self.units.items()
        )
        return SourceResult(
            report=SourceReport(
                name="fake",
                fetch_outcome=FetchOutcome.OK,
                examined=len(obs),
                recognized=len(obs),
                unrecognized=0,
                observed_format_version=ADAPTER_FORMAT_VERSION,
            ),
            observations=obs,
            unobservable=frozenset(),
            complete=self.complete,
            scope=self.scope,
        )


def _review(ident: str, at: datetime = REVIEW_AT) -> tuple[MotionEvent, ...]:
    return (MotionEvent("review", f"r-{ident}", at),)


def _source(clock: FakeClock, n: int) -> Source:
    src = Source(clock=clock)
    for i in range(n):
        ident = f"o/r#{i:03d}"
        src.units[ident] = (_review(ident), True)
    return src


def _tick(state: Path, src: Source, clock: FakeClock, now: datetime, **kw: Any) -> TickOutcome:
    return asyncio.run(
        run_tick(
            paths=TickPaths(state_dir=state),
            adapters=[src],
            now=lambda: now,
            monotonic=clock,
            out=io.StringIO(),
            **kw,
        )
    )


def _lines(outcome: TickOutcome, kind: str) -> list[dict[str, Any]]:
    return [line for line in outcome.lines if line["kind"] == kind]


def _records(state: Path) -> dict[str, Any]:
    data = json.loads((state / "stall-ledger.json").read_text(encoding="utf-8"))
    records = data["records"]
    assert isinstance(records, dict)
    return records


# ── A4': the first tick after a cold start saves ──────────────────────────────────────


def test_cold_start_tick_saves_and_opens_everything(tmp_path: Path) -> None:
    """Store absent: every unit opens ``epoch_unknown`` in the same tick, with no per-unit
    fetch (the remedy-marker body fetch that used to run here is gone)."""
    clock = FakeClock()
    src = _source(clock, 40)
    out = _tick(tmp_path / "s", src, clock, NOW, t_tick_max=timedelta(minutes=10))
    assert out.aborted is None
    assert out.wrote_store
    records = _records(tmp_path / "s")
    assert len(records) == 40
    assert clock.t == 0.0
    for r in records.values():
        assert r["flags"] == ["epoch_unknown"]
        assert set(r["evidence"]) == {"motion_at_open"}
    beat = _lines(out, "heartbeat")[-1]
    assert beat["budget_exhausted"] is False
    assert all(x["flags"] == ["epoch_unknown"] for x in _lines(out, "open"))


# ── C2 / C4: the timing values ─────────────────────────────────────────────────────────


def _ps1_duration(name: str) -> timedelta:
    text = (REPO / "deploy" / "Register-StallLedgerTask.ps1").read_text(encoding="utf-8")
    m = re.search(rf"^\${name} = 'PT(\d+)M'$", text, re.MULTILINE)
    assert m, f"${name} not found as a PT<n>M literal"
    return timedelta(minutes=int(m.group(1)))


def test_timing_inequalities() -> None:
    assert timing.T_TICK_MAX < timing.T_LOCK_STALE
    assert timing.T_TICK_MAX < timing.HEARTBEAT_INTERVAL
    assert timing.T_LOCK_STALE < timing.HEARTBEAT_INTERVAL
    # msg-5747 advisory: the fetch window must hold at least one fetch.
    assert timing.T_TICK_MAX - timing.FETCH_MARGIN >= timing.FETCH_TIMEOUT
    assert (
        timing.check_timing(t_tick_max=timing.T_TICK_MAX, fetch_timeout=timing.FETCH_TIMEOUT)
        is None
    )


def test_scheduled_task_uses_the_timing_values() -> None:
    assert _ps1_duration("HeartbeatInterval") == timing.HEARTBEAT_INTERVAL
    assert _ps1_duration("ExecutionTimeLimit") == timing.T_LOCK_STALE


def test_driver_and_adapter_defaults_are_the_timing_values() -> None:
    from spirrow_mindwire.stall_ledger.adapters import DEFAULT_FETCH_TIMEOUT
    from spirrow_mindwire.stall_ledger.driver import DEFAULT_T_TICK_MAX

    assert DEFAULT_T_TICK_MAX == timing.T_TICK_MAX
    assert DEFAULT_FETCH_TIMEOUT == timing.FETCH_TIMEOUT


@pytest.mark.parametrize(
    ("tick", "fetch"),
    [(timedelta(minutes=2), timedelta(seconds=30)), (timedelta(minutes=3), timedelta(minutes=2))],
)
def test_check_timing_rejects_a_window_without_room_for_one_fetch(
    tick: timedelta, fetch: timedelta
) -> None:
    assert timing.check_timing(t_tick_max=tick, fetch_timeout=fetch) is not None


def test_cli_refuses_an_override_with_no_fetch_room(tmp_path: Path) -> None:
    path = REPO / "scripts" / "stall_ledger_tick.py"
    spec = importlib.util.spec_from_file_location("_d16c_stall_ledger_tick", path)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cli
    spec.loader.exec_module(cli)
    with pytest.raises(SystemExit) as exc:
        cli.main(["--data-dir", str(tmp_path), "--t-tick-max-seconds", "130"])
    assert exc.value.code == 2
    assert not (tmp_path / "state").exists()


def _load_cli() -> Any:
    path = REPO / "scripts" / "stall_ledger_tick.py"
    spec = importlib.util.spec_from_file_location("_d16c_stall_ledger_tick_run", path)
    assert spec and spec.loader
    cli = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = cli
    spec.loader.exec_module(cli)
    return cli


def test_cli_runs_a_full_tick_and_passes_the_fetch_timeout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The PR-gate on 2cf12bc asked whether `_tick` binds `fetch_timeout`; only the refusal
    # branch of `main()` was exercised. Drive the success path end to end (quarantine-only
    # source, no network) and check the value the CLI hands to `run_tick`.
    cli = _load_cli()
    seen: dict[str, Any] = {}
    real_run_tick = cli.run_tick

    async def spy(**kwargs: Any) -> Any:
        seen.update(kwargs)
        return await real_run_tick(**kwargs)

    monkeypatch.setattr(cli, "run_tick", spy)
    code = cli.main(["--data-dir", str(tmp_path), "--fetch-timeout-seconds", "20"])
    assert code == 0
    assert seen["fetch_timeout"] == timedelta(seconds=20)
    assert seen["t_tick_max"] == timing.T_TICK_MAX
    lines = [json.loads(line) for line in capsys.readouterr().out.splitlines() if line.strip()]
    heartbeat = [line for line in lines if line.get("kind") == "heartbeat"]
    assert len(heartbeat) == 1
    assert heartbeat[0]["budget_exhausted"] is False


def test_cli_fetch_timeout_override_reaches_every_network_bound(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PR-gate on 96c41b4: the budget must not believe a fetch takes <= N seconds while
    # the adapter can block longer. Pin that one `--fetch-timeout-seconds` value sizes
    # the budget AND bounds every network call: each adapter's `_bounded` timeout and
    # the GitHub HTTP client's own timeout.
    from spirrow_mindwire.github import client as gh_client
    from spirrow_mindwire.magickit import client as mk_client

    cli = _load_cli()
    seen: dict[str, Any] = {}

    class FakeGitHub:
        def __init__(self, *, timeout_seconds: float) -> None:
            seen["github_timeout_seconds"] = timeout_seconds

        async def aclose(self) -> None:
            pass

    class FakeMcp:
        def __init__(self, url: Any) -> None:
            pass

    async def spy(**kwargs: Any) -> None:
        seen.update(kwargs)

    monkeypatch.setattr(gh_client, "GitHubClient", FakeGitHub)
    monkeypatch.setattr(mk_client, "StreamableHttpChatroomMcp", FakeMcp)
    monkeypatch.setattr(cli, "run_tick", spy)
    argv = ["--data-dir", str(tmp_path), "--fetch-timeout-seconds", "5"]
    argv += ["--repo", "o/r", "--project", "p"]
    assert cli.main(argv) == 0
    want = timedelta(seconds=5)
    assert seen["fetch_timeout"] == want
    assert seen["github_timeout_seconds"] == 5.0
    network = [a for a in seen["adapters"] if not isinstance(a, QuarantineFileAdapter)]
    assert {type(a).__name__ for a in network} == {"GitHubOpenPrAdapter", "ChatroomThreadAdapter"}
    assert all(a._timeout == want for a in network)
