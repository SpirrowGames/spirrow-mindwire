"""Scheduled sweep CLI: run record, latch, clear-latch, digest rows, design_threads config.

T-pr-review-threads-outlive-their-prs msg-11654 §3-§5, msg-11703 §1 item 3.
"""

from __future__ import annotations

import asyncio
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.filesystem.atomic import atomic_write_text
from spirrow_mindwire.pr_review_sweep import scheduled_cli as cli
from spirrow_mindwire.pr_review_sweep.config import (
    SweepConfig,
    SweepConfigError,
    load_sweep_config,
    parse_sweep_config,
)
from spirrow_mindwire.pr_review_sweep.phase1 import LedgerRow, Phase1Class
from spirrow_mindwire.pr_review_sweep.phase2 import (
    AttemptOutcome,
    AttemptResult,
    NotReached,
    Phase2Report,
    Phase2Settings,
    State,
)
from spirrow_mindwire.pr_review_sweep.scheduled import ScheduledInputs

_NOW = datetime(2026, 12, 9, 23, 0, tzinfo=UTC)

_P = "spirrow-mindwire"
_EXAMPLE = Path(__file__).resolve().parents[1] / "deploy" / "pr_review_sweep.json.example"
_CONFIG = parse_sweep_config(
    {
        "schema_version": 1,
        "projects": [{"project": _P, "owner": "SpirrowGames", "repo": _P}],
        "design_threads": [
            {"project": _P, "thread_id": "T-pr-review-threads-outlive-their-prs", "reason": "x y"}
        ],
    }
)


def _row(n: int) -> LedgerRow:
    return LedgerRow(
        f"T-pr-review-{_P}-{n}",
        _P,
        Phase1Class.TERMINAL_MERGED,
        "pr-merged",
        "active",
        f"SpirrowGames/{_P}#{n}",
        _NOW,
        None,
        f"{n:040x}",
    )


class _Tick:
    def __init__(
        self, *, aborted: bool = False, raises: bool = False, raises_after_close: bool = False
    ) -> None:
        self.aborted = aborted
        self.raises = raises
        self.raises_after_close = raises_after_close
        self.seen: list[tuple[ScheduledInputs, Phase2Settings]] = []

    async def __call__(
        self,
        inputs: ScheduledInputs,
        state: State,
        now: datetime,
        settings: Phase2Settings,
        report: Phase2Report,
    ) -> Phase2Report:
        self.seen.append((inputs, settings))
        if self.raises:
            raise RuntimeError("boom")
        report.rows = [_row(1)]
        report.preclassified = [
            {
                "project": _P,
                "thread_id": _row(1).thread_id,
                "class": "pass",
                "reason": "ok",
                "pr": _row(1).pr,
            },
            {
                "project": _P,
                "thread_id": _row(2).thread_id,
                "class": "proof-gap",
                "reason": "r",
                "pr": _row(2).pr,
            },
        ]
        if self.aborted:
            report.aborted = (_P, _row(3).thread_id, "thread read failed")
            report.not_reached = [(_row(1), NotReached.ABORTED)]
        elif settings.enabled:
            report.attempts.append(AttemptOutcome(_row(1), AttemptResult.CLOSED, "resolved"))
            if self.raises_after_close:
                raise RuntimeError("boom after a close")
        else:
            report.would_attempt = [_row(1)]
        return report


def _run(
    tick: _Tick, state_dir: Path, *, enable: bool = True, config: SweepConfig = _CONFIG
) -> tuple[dict[str, Any], Path]:
    record, path = _run_maybe(tick, state_dir, enable=enable, config=config)
    assert path is not None, record.get("persist_errors")
    return record, path


def _run_maybe(
    tick: _Tick, state_dir: Path, *, enable: bool = True, config: SweepConfig = _CONFIG
) -> tuple[dict[str, Any], Path | None]:
    return asyncio.run(
        cli.run_once(
            tick,
            config,
            state_dir,
            requested_enable=enable,
            max_attempts=10,
            author="Heisenberg",
            role="integrator",
            now=lambda: _NOW,
        )
    )


# --- the run record -----------------------------------------------------------------------


def test_record_lists_closed_with_merged_head_and_not_closed_with_class(tmp_path: Path) -> None:
    tick = _Tick()
    record, path = _run(tick, tmp_path)
    assert record["closed"] == [
        {
            "project": _P,
            "thread_id": _row(1).thread_id,
            "pr": _row(1).pr,
            "merged_head": _row(1).head_sha,
        }
    ]
    assert record["not_closed"] == [
        {
            "project": _P,
            "thread_id": _row(2).thread_id,
            "class": "proof-gap",
            "reason": "r",
            "pr": _row(2).pr,
        }
    ]
    assert record["closing"] is True and record["stopped"] is False
    assert path == tmp_path / "runs" / "2026-12-09.jsonl"
    assert (
        json.loads(path.read_text(encoding="utf-8").splitlines()[0])["run_id"] == record["run_id"]
    )
    _, settings = tick.seen[0]
    assert settings.run_id == record["run_id"] and settings.max_attempts == 10
    assert (tmp_path / f"{_P}.json").exists()


def test_tick_gets_projects_and_design_threads_from_config(tmp_path: Path) -> None:
    tick = _Tick()
    _run(tick, tmp_path)
    inputs, _ = tick.seen[0]
    assert inputs.projects == (_P,)
    assert inputs.design_threads == frozenset({(_P, "T-pr-review-threads-outlive-their-prs")})


def test_dry_run_writes_a_record_but_no_state(tmp_path: Path) -> None:
    record, _ = _run(_Tick(), tmp_path, enable=False)
    assert record["closing"] is False and record["closed"] == []
    assert not (tmp_path / f"{_P}.json").exists()


# --- the latch -----------------------------------------------------------------------------


def test_stop_sets_the_latch(tmp_path: Path) -> None:
    record, _ = _run(_Tick(aborted=True), tmp_path)
    assert record["stopped"] is True
    latch = cli.read_latch(tmp_path)
    assert latch is not None and latch["run_id"] == record["run_id"]
    assert "thread read failed" in latch["reasons"][0]


def test_exception_is_recorded_and_sets_the_latch(tmp_path: Path) -> None:
    record, path = _run(_Tick(raises=True), tmp_path)
    assert record["stops"][0].startswith("exception: RuntimeError")
    assert cli.read_latch(tmp_path) is not None
    assert path.exists()


def test_exception_after_a_close_keeps_the_close_in_the_record(tmp_path: Path) -> None:
    record, path = _run(_Tick(raises_after_close=True), tmp_path)
    assert record["closed"] == [
        {
            "project": _P,
            "thread_id": _row(1).thread_id,
            "pr": _row(1).pr,
            "merged_head": _row(1).head_sha,
        }
    ]
    assert record["closing"] is True and record["attempted"] == 1
    assert record["stops"] == ["exception: RuntimeError: boom after a close"]
    assert [c["thread_id"] for c in record["not_closed"]] == [_row(2).thread_id]
    assert cli.read_latch(tmp_path) is not None
    assert (tmp_path / f"{_P}.json").exists()
    on_disk = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert on_disk["closed"] == record["closed"]
    shown = " | ".join(cli.digest_lines(tmp_path, _NOW))
    assert "closed 1," in shown and _row(1).thread_id in shown


def test_set_latch_makes_the_run_dry(tmp_path: Path) -> None:
    _run(_Tick(aborted=True), tmp_path)
    tick = _Tick()
    record, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False
    assert record["closing"] is False and record["closed"] == []
    assert record["latched_before"] is not None


@pytest.mark.parametrize("text", ["{not json", "[]", '{"set": "yes"}'])
def test_corrupt_latch_counts_as_set(tmp_path: Path, text: str) -> None:
    (tmp_path / cli.LATCH_FILE).write_text(text, encoding="utf-8")
    assert cli.read_latch(tmp_path) is not None
    tick = _Tick()
    _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False


def test_clear_latch_is_logged_and_lets_runs_close_again(tmp_path: Path) -> None:
    _run(_Tick(aborted=True), tmp_path)
    entry = cli.clear_latch(tmp_path, "Heisenberg", "cause read in thread", _NOW)
    assert entry["by"] == "Heisenberg" and entry["latch"]["set"] is True
    log = [json.loads(x) for x in (tmp_path / cli.LATCH_LOG_FILE).read_text().splitlines()]
    assert [x["action"] for x in log] == ["set", "clear"]
    assert cli.read_latch(tmp_path) is None
    tick = _Tick()
    _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is True


def test_clear_latch_refuses_when_unset_or_blank(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="not set"):
        cli.clear_latch(tmp_path, "a", "b", _NOW)
    _run(_Tick(aborted=True), tmp_path)
    with pytest.raises(ValueError, match="non-empty"):
        cli.clear_latch(tmp_path, "a", " ", _NOW)


def test_clear_latch_cli_exit_codes(tmp_path: Path) -> None:
    args = ["--state-dir", str(tmp_path), "clear-latch", "--by", "a", "--reason", "b"]
    assert cli.main(args) == 2
    _run(_Tick(aborted=True), tmp_path)
    assert cli.main(args) == 0


# --- main ------------------------------------------------------------------------------------


def _write_config(tmp_path: Path) -> Path:
    path = tmp_path / "c.json"
    path.write_text(
        json.dumps({"schema_version": 1, "projects": [{"project": _P, "owner": "o", "repo": "r"}]}),
        encoding="utf-8",
    )
    return path


def test_main_exit_codes(tmp_path: Path) -> None:
    config = str(_write_config(tmp_path))
    base = ["--state-dir", str(tmp_path / "s"), "run", "--config", config, "--enable"]
    assert cli.main(base, tick=_Tick()) == 0
    assert cli.main(base, tick=_Tick(aborted=True)) == 3
    assert cli.main(base, tick=_Tick(raises=True)) == 1


@pytest.mark.parametrize("cap", [0, 11, 100, -1])
def test_cap_above_ten_is_refused(tmp_path: Path, cap: int) -> None:
    tick = _Tick()
    with pytest.raises(ValueError, match=r"1\.\.10"):
        asyncio.run(
            cli.run_once(
                tick,
                _CONFIG,
                tmp_path / "a",
                requested_enable=True,
                max_attempts=cap,
                author="Heisenberg",
                role="integrator",
                now=lambda: _NOW,
            )
        )
    config = str(_write_config(tmp_path))
    args = ["--state-dir", str(tmp_path / "s"), "run", "--config", config, "--enable"]
    assert cli.main([*args, "--max-attempts", str(cap)], tick=tick) == 2
    assert tick.seen == []
    assert not (tmp_path / "a").exists() and not (tmp_path / "s").exists()


def test_cap_of_ten_is_accepted(tmp_path: Path) -> None:
    config = str(_write_config(tmp_path))
    args = ["--state-dir", str(tmp_path / "s"), "run", "--config", config, "--enable"]
    tick = _Tick()
    assert cli.main([*args, "--max-attempts", "10"], tick=tick) == 0
    assert tick.seen[0][1].max_attempts == 10


@pytest.mark.parametrize("bad", ["missing", "invalid"])
def test_missing_or_invalid_config_means_no_run(tmp_path: Path, bad: str) -> None:
    path = tmp_path / "c.json"
    if bad == "invalid":
        path.write_text("{}", encoding="utf-8")
    tick = _Tick()
    args = ["--state-dir", str(tmp_path / "s"), "run", "--config", str(path), "--enable"]
    assert cli.main(args, tick=tick) == 2
    assert tick.seen == []
    assert not (tmp_path / "s").exists()


# --- digest rows -------------------------------------------------------------------------------


def test_show_says_no_runs(tmp_path: Path) -> None:
    lines = cli.digest_lines(tmp_path, _NOW)
    assert lines[0] == "no runs in the last 24h"


def test_show_lists_runs_closes_stops_and_latch(tmp_path: Path) -> None:
    record, _ = _run(_Tick(), tmp_path)
    _run(_Tick(aborted=True), tmp_path)
    lines = cli.digest_lines(tmp_path, _NOW + timedelta(minutes=5))
    text = "\n".join(lines)
    assert f"{record['run_id']} (close): closed 1, not closed 1 [proof-gap 1]" in text
    assert f"closed {_P}/{_row(1).thread_id} {_row(1).pr} {'0' * 12}" in text
    assert "STOP: aborted at" in text
    assert "LATCH SET" in text


def test_show_ignores_runs_older_than_the_window(tmp_path: Path) -> None:
    _run(_Tick(), tmp_path)
    assert cli.digest_lines(tmp_path, _NOW + timedelta(hours=30))[0] == "no runs in the last 24h"


def test_show_reports_an_unreadable_record_line(tmp_path: Path) -> None:
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "2026-12-09.jsonl").write_text("garbage\n", encoding="utf-8")
    assert any("unreadable record" in x for x in cli.digest_lines(tmp_path, _NOW))


# --- design_threads in the config --------------------------------------------------------------


def test_example_config_lists_exactly_this_thread() -> None:
    config = load_sweep_config(_EXAMPLE)
    assert [(d.project, d.thread_id) for d in config.design_threads] == [
        ("spirrow-mindwire", "T-pr-review-threads-outlive-their-prs")
    ]


def _with_design(item: Any) -> dict[str, Any]:
    return {
        "schema_version": 1,
        "projects": [{"project": _P, "owner": "o", "repo": "r"}],
        "design_threads": item,
    }


@pytest.mark.parametrize(
    "item",
    [
        {"x": 1},
        [1],
        [{"project": _P, "thread_id": "T"}],
        [{"project": _P, "thread_id": "T", "reason": "unknown"}],
        [
            {"project": _P, "thread_id": "T", "reason": "a"},
            {"project": _P, "thread_id": "T", "reason": "b"},
        ],
    ],
)
def test_bad_design_threads_are_refused(item: Any) -> None:
    with pytest.raises(SweepConfigError):
        parse_sweep_config(_with_design(item))


def test_design_threads_absent_is_empty() -> None:
    payload = _with_design(None)
    del payload["design_threads"]
    assert parse_sweep_config(payload).design_threads == ()


# --- gate round 3 @ 9ceec257 (msg-12169), ruled in msg-12171 ------------------------------


def test_invalid_utf8_latch_counts_as_set_and_can_be_cleared(tmp_path: Path) -> None:
    """Objection 6: undecodable bytes are an unreadable latch: set, dry, clearable."""
    (tmp_path / cli.LATCH_FILE).write_bytes(b"\xff")
    latch = cli.read_latch(tmp_path)
    assert latch is not None and "unreadable" in latch["reasons"][0]
    tick = _Tick()
    record, path = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False and record["closing"] is False
    assert path.exists()
    (tmp_path / cli.LATCH_FILE).write_bytes(b"\xff")
    entry = cli.clear_latch(tmp_path, "Heisenberg", "corrupt latch replaced", _NOW)
    assert "unreadable" in entry["latch"]["reasons"][0]
    assert cli.read_latch(tmp_path) is None
    log = [json.loads(x) for x in (tmp_path / cli.LATCH_LOG_FILE).read_text().splitlines()]
    assert log[-1]["action"] == "clear"


def test_enable_closes_a_passing_ledger(tmp_path: Path) -> None:
    """msg-12199 flip: ``run --enable`` with a clear latch closes the passing ledger."""
    assert cli.SCHEDULED_CLOSE_SHIPPED is True
    tick = _Tick()
    record, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is True
    assert record["closing"] is True and [c["thread_id"] for c in record["closed"]] == [
        _row(1).thread_id
    ]
    assert "enable_refused" not in record
    argv = ["--state-dir", str(tmp_path / "m"), "run", "--config", str(_write_config(tmp_path))]
    assert cli.main([*argv, "--enable"], tick=_Tick()) == 0


def test_historical_enable_refused_record_is_still_shown(tmp_path: Path) -> None:
    """A record #683 wrote (``enable_refused``, ``closing`` false) still reads in ``show``."""
    historical = {
        "run_id": "20261209T220000Z-683683aa",
        "started_at": "2026-12-09T22:00:00+00:00",
        "ended_at": "2026-12-09T22:00:01+00:00",
        "requested_enable": True,
        "closing": False,
        "attempted": 0,
        "latched_before": None,
        "closed": [],
        "refused": [],
        "not_closed": [],
        "not_closed_counts": {},
        "not_reached": [],
        "stopped": False,
        "stops": [],
        "warnings": [],
        "enable_refused": "scheduled closing ships in the follow-up PR "
        "(T-pr-review-threads-outlive-their-prs round 3 #2/#3/#4/#5/#8)",
    }
    (tmp_path / "runs").mkdir()
    (tmp_path / "runs" / "2026-12-09.jsonl").write_text(
        json.dumps(historical) + "\n", encoding="utf-8"
    )
    lines = cli.digest_lines(tmp_path, _NOW)
    assert lines[0] == "20261209T220000Z-683683aa (dry run): closed 0, not closed 0"
    assert lines[1] == f"  enable refused: {historical['enable_refused']}"


def test_state_write_failure_still_sets_the_latch_and_records(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3 #2: a failed retry-state write is a stop; latch and record still happen."""

    def failing_write_state(*_: Any) -> None:
        raise OSError("disk said no")

    monkeypatch.setattr(cli, "write_state", failing_write_state)
    record, path = _run(_Tick(), tmp_path)
    assert any(s.startswith("state write failed: ") for s in record["stops"])
    assert record["stopped"] is True
    latch = cli.read_latch(tmp_path)
    assert latch is not None and latch["run_id"] == record["run_id"]
    assert path.exists()
    assert record["closed"] and record["persist_errors"] == []
    assert not (tmp_path / cli.RUNNING_FILE).exists()


def test_latch_and_record_failures_are_each_attempted_and_exit_nonzero(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Round 3 #2: a failing latch write does not skip the record, and the reverse."""

    def failing_set_latch(*_: Any) -> None:
        raise OSError("latch disk said no")

    monkeypatch.setattr(cli, "set_latch", failing_set_latch)
    record, path = _run(_Tick(aborted=True), tmp_path)
    assert record["persist_errors"] == ["latch write failed: latch disk said no"]
    on_disk = json.loads(path.read_text(encoding="utf-8").splitlines()[0])
    assert on_disk["persist_errors"] == record["persist_errors"]
    # Gate round 1 #1: no latch was set, so the marker stays and the next run is dry.
    assert cli.read_latch(tmp_path) is None
    assert (tmp_path / cli.RUNNING_FILE).exists()
    monkeypatch.undo()
    tick = _Tick()
    record, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False and record["closed"] == []
    latch = cli.read_latch(tmp_path)
    assert latch is not None and "did not finish" in latch["reasons"][0]

    def failing_append(*_: Any) -> Path:
        raise OSError("record disk said no")

    monkeypatch.setattr(cli, "append_record", failing_append)
    state_dir = tmp_path / "s2"
    record, maybe = _run_maybe(_Tick(aborted=True), state_dir)
    assert maybe is None
    assert record["persist_errors"] == ["record append failed: record disk said no"]
    assert cli.read_latch(state_dir) is not None
    # The record was not appended, so the marker stays: the next run latches on it.
    assert (state_dir / cli.RUNNING_FILE).exists()
    config = _write_config(tmp_path)
    argv = ["--state-dir", str(tmp_path / "s3"), "run", "--config", str(config), "--enable"]
    assert cli.main(argv, tick=_Tick()) == 4


def test_leftover_marker_latches_and_makes_the_run_dry(tmp_path: Path) -> None:
    """Round 3 #3: a marker left by a killed run sets the latch naming it; this run is dry."""
    (tmp_path / cli.RUNNING_FILE).write_text(
        json.dumps({"run_id": "20261209T000000Z-deadbeef", "started_at": "x"}), encoding="utf-8"
    )
    tick = _Tick()
    record, path = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False
    assert record["closing"] is False and record["closed"] == []
    assert record["stops"][0] == "run 20261209T000000Z-deadbeef did not finish"
    latch = cli.read_latch(tmp_path)
    assert latch is not None
    assert "run 20261209T000000Z-deadbeef did not finish" in latch["reasons"]
    assert path.exists()
    assert not (tmp_path / cli.RUNNING_FILE).exists()
    # Gate round 1 #5: a clean recovery sets the latch once, not twice.
    log = [json.loads(x) for x in (tmp_path / cli.LATCH_LOG_FILE).read_text().splitlines()]
    assert [x["action"] for x in log] == ["set"]


def test_unwritable_marker_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Round 3 #3: if the marker cannot be written the run is dry and stops."""

    def failing(path: Path, text: str) -> None:
        if path.name == cli.RUNNING_FILE:
            raise OSError("marker disk said no")
        atomic_write_text(path, text)

    monkeypatch.setattr(cli, "atomic_write_text", failing)
    tick = _Tick()
    record, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False and record["closed"] == []
    assert record["stops"][0].startswith("run marker write failed")
    assert record["persist_errors"][0].startswith("run marker write failed")
    assert cli.read_latch(tmp_path) is not None


def test_unwritable_marker_exits_4(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """PR #709 gate round 1 #2: a marker write failure is a persist failure through ``main``."""

    def failing(path: Path, text: str) -> None:
        if path.name == cli.RUNNING_FILE:
            raise OSError("marker disk said no")
        atomic_write_text(path, text)

    monkeypatch.setattr(cli, "atomic_write_text", failing)
    argv = ["--state-dir", str(tmp_path / "s"), "run", "--config", str(_write_config(tmp_path))]
    assert cli.main([*argv, "--enable"], tick=_Tick()) == 4
    assert "run marker write failed: marker disk said no" in capsys.readouterr().err


def test_marker_is_present_while_the_tick_runs(tmp_path: Path) -> None:
    """Round 3 #3: the marker exists before the tick, so a kill mid-tick leaves it behind."""
    seen: list[dict[str, Any]] = []

    class _Peek(_Tick):
        async def __call__(self, *args: Any) -> Phase2Report:
            seen.append(json.loads((tmp_path / cli.RUNNING_FILE).read_text(encoding="utf-8")))
            return await super().__call__(*args)

    record, _ = _run(_Peek(), tmp_path)
    assert seen and seen[0]["run_id"] == record["run_id"]
    assert not (tmp_path / cli.RUNNING_FILE).exists()


def test_held_lock_blocks_run_and_clear(tmp_path: Path) -> None:
    """Round 3 #8: while the lock is held, run writes nothing and clear-latch refuses."""
    state_dir = tmp_path / "s"
    _run(_Tick(aborted=True), state_dir)
    latch_before = (state_dir / cli.LATCH_FILE).read_text(encoding="utf-8")
    log_before = (state_dir / cli.LATCH_LOG_FILE).read_text(encoding="utf-8")
    config = _write_config(tmp_path)
    with cli.StateLock(state_dir):
        tick = _Tick()
        with pytest.raises(cli.LockHeldError):
            _run(tick, state_dir)
        assert tick.seen == []
        with pytest.raises(cli.LockHeldError):
            cli.clear_latch(state_dir, "a", "b", _NOW)
        argv = ["--state-dir", str(state_dir), "run", "--config", str(config), "--enable"]
        assert cli.main(argv, tick=_Tick()) == 3
        clear = ["--state-dir", str(state_dir), "clear-latch", "--by", "a", "--reason", "b"]
        assert cli.main(clear) == 3
    assert (state_dir / cli.LATCH_FILE).read_text(encoding="utf-8") == latch_before
    assert (state_dir / cli.LATCH_LOG_FILE).read_text(encoding="utf-8") == log_before
    runs = list((state_dir / cli.RUNS_DIR).glob("*.jsonl"))
    assert sum(len(p.read_text(encoding="utf-8").splitlines()) for p in runs) == 1
    assert not (state_dir / cli.RUNNING_FILE).exists()
    cli.clear_latch(state_dir, "a", "b", _NOW)
    assert cli.read_latch(state_dir) is None


# --- round 4 #4 / msg-12384 item 3: a cleared latch always has its log line ----------------


def _log(state_dir: Path) -> list[dict[str, Any]]:
    path = state_dir / cli.LATCH_LOG_FILE
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


@pytest.mark.parametrize("order", ["clear-then-set", "set-then-clear"])
def test_set_and_clear_serialize_in_either_order(tmp_path: Path, order: str) -> None:
    """A clear overlapping a run is refused (the run holds the lock); afterwards the later
    operation wins: a later set survives an earlier clear, and a later clear is logged."""
    _run(_Tick(aborted=True), tmp_path)
    refused: list[BaseException] = []

    class _Overlap(_Tick):
        async def __call__(self, *args: Any) -> Phase2Report:
            try:
                cli.clear_latch(tmp_path, "op", "overlapping clear", _NOW)
            except cli.LockHeldError as exc:
                refused.append(exc)
            return await super().__call__(*args)

    if order == "clear-then-set":
        cli.clear_latch(tmp_path, "op", "first", _NOW)
        record, _ = _run(_Overlap(aborted=True), tmp_path)
        assert refused
        latch = cli.read_latch(tmp_path)
        assert latch is not None and latch["run_id"] == record["run_id"]
        assert [x["action"] for x in _log(tmp_path)] == ["set", "clear", "set"]
    else:
        record, _ = _run(_Overlap(aborted=True), tmp_path)
        assert refused
        cli.clear_latch(tmp_path, "op", "after the run", _NOW)
        assert cli.read_latch(tmp_path) is None
        log = _log(tmp_path)
        assert [x["action"] for x in log] == ["set", "set", "clear"]
        assert log[-1]["latch"]["run_id"] == record["run_id"]
        assert log[-1]["reason"] == "after the run"


@pytest.mark.parametrize("fail_at", ["log-append", "log-fsync", "latch-replace"])
def test_clear_latch_write_failure_keeps_the_latch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fail_at: str
) -> None:
    """A failed clear leaves the latch set; a latch is never cleared without its line."""
    _run(_Tick(aborted=True), tmp_path)
    latch_before = (tmp_path / cli.LATCH_FILE).read_bytes()
    if fail_at == "log-append":

        def failing_append(path: Path, record: dict[str, Any]) -> None:
            raise OSError("log disk said no")

        monkeypatch.setattr(cli, "_append_line", failing_append)
    elif fail_at == "log-fsync":

        def failing_fsync(fd: int) -> None:
            raise OSError("fsync said no")

        monkeypatch.setattr(os, "fsync", failing_fsync)
    else:

        def failing_write(path: Path, text: str) -> None:
            raise OSError("latch disk said no")

        monkeypatch.setattr(cli, "atomic_write_text", failing_write)
    args = ["--state-dir", str(tmp_path), "clear-latch", "--by", "a", "--reason", "b"]
    assert cli.main(args) == 4
    monkeypatch.undo()
    assert (tmp_path / cli.LATCH_FILE).read_bytes() == latch_before
    assert cli.read_latch(tmp_path) is not None
    # A failed fsync comes after the write: the clear line may be there, the latch is set.
    actions = [x["action"] for x in _log(tmp_path)]
    assert actions == (["set"] if fail_at == "log-append" else ["set", "clear"])


def test_append_after_a_truncated_tail_starts_a_new_line(tmp_path: Path) -> None:
    """PR #709 gate round 1 #3: a fragment an interrupted append left is kept on its own
    line, and the next clear's entry is an independently parseable line."""
    _run(_Tick(aborted=True), tmp_path)
    log_path = tmp_path / cli.LATCH_LOG_FILE
    with log_path.open("a", encoding="utf-8", newline="\n") as fh:
        fh.write('{"action": "set", "run_')
    cli.clear_latch(tmp_path, "op", "after a torn write", _NOW)
    assert cli.read_latch(tmp_path) is None
    lines = log_path.read_text(encoding="utf-8").splitlines()
    assert lines[-2] == '{"action": "set", "run_'
    last = json.loads(lines[-1])
    assert last["action"] == "clear" and last["reason"] == "after a torn write"


def test_marker_and_latch_failures_together_make_the_next_run_dry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #709 gate round 2 #1: a stopped run whose marker and latch both failed, but whose
    record was appended, still makes the next healthy enabled run dry; ``clear-latch`` is
    the recovery, and after it runs close again without re-latching."""

    def failing(path: Path, text: str) -> None:
        if path.name in (cli.RUNNING_FILE, cli.LATCH_FILE):
            raise OSError("create disk said no")
        atomic_write_text(path, text)

    monkeypatch.setattr(cli, "atomic_write_text", failing)
    first, path = _run(_Tick(aborted=True), tmp_path)
    assert first["stopped"] is True and first["latch_missing"] is True
    assert json.loads(path.read_text(encoding="utf-8").splitlines()[-1])["latch_missing"] is True
    assert cli.read_latch(tmp_path) is None
    assert not (tmp_path / cli.RUNNING_FILE).exists()
    monkeypatch.undo()

    tick = _Tick()
    second, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False and second["closed"] == []
    reason = f"run {first['run_id']} stopped but its latch was not written"
    assert second["stops"] == [reason] and second["latch_missing"] is False
    latch = cli.read_latch(tmp_path)
    assert latch is not None and latch["reasons"] == [reason]
    assert [x["action"] for x in _log(tmp_path)] == ["set"]
    assert "  LATCH NOT WRITTEN: the next run sets it and runs dry" in cli.digest_lines(
        tmp_path, _NOW
    )

    cli.clear_latch(tmp_path, "op", "storage fixed", _NOW)
    tick = _Tick()
    third, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is True and third["closed"]
    assert third["stops"] == [] and cli.read_latch(tmp_path) is None


def test_record_without_latch_missing_calls_for_no_stop(tmp_path: Path) -> None:
    """A stopped record written before PR #709 (no ``latch_missing``) whose latch an
    operator cleared does not re-latch."""
    runs = tmp_path / cli.RUNS_DIR
    runs.mkdir(parents=True)
    old = {"run_id": "20261209T220000Z-683683aa", "started_at": _NOW.isoformat(), "stopped": True}
    (runs / "2026-12-09.jsonl").write_text(json.dumps(old) + "\n", encoding="utf-8")
    tick = _Tick()
    record, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is True and record["stops"] == []


@pytest.mark.parametrize("tail", [b'{"run_id": "x", "stopp', b"[1, 2]", b"\xff"])
def test_unreadable_last_record_latches_and_makes_the_run_dry(tmp_path: Path, tail: bytes) -> None:
    """PR #709 gate round 2 #1: a last record that cannot be read could be a stopped run
    whose latch was lost, so it latches (fail-closed). The next record starts on its own
    line, so after ``clear-latch`` runs close again — also when the damaged line is not
    UTF-8 (gate round 3 #2: only the last line is decoded)."""
    _run(_Tick(), tmp_path, enable=False)
    record_file = next((tmp_path / cli.RUNS_DIR).glob("*.jsonl"))
    with record_file.open("ab") as fh:
        fh.write(tail)
    tick = _Tick()
    record, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False
    assert record["stops"][0].startswith("last run record unreadable: ")
    assert cli.read_latch(tmp_path) is not None
    cli.clear_latch(tmp_path, "op", "checked the torn record", _NOW)
    tick = _Tick()
    _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is True


def test_unlistable_runs_dir_latches_and_makes_the_run_dry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """PR #709 gate round 3 #1: a ``runs/`` that exists but cannot be listed is not an
    empty history. With an unresolved ``latch_missing`` record behind it and no marker or
    latch, the run latches and stays dry; a missing ``runs/`` is still no history."""
    assert cli.last_record(tmp_path) == (None, None)

    def failing(path: Path, text: str) -> None:
        if path.name in (cli.RUNNING_FILE, cli.LATCH_FILE):
            raise OSError("create disk said no")
        atomic_write_text(path, text)

    monkeypatch.setattr(cli, "atomic_write_text", failing)
    first, _ = _run(_Tick(aborted=True), tmp_path)
    assert first["latch_missing"] is True and cli.read_latch(tmp_path) is None
    monkeypatch.undo()

    runs = tmp_path / cli.RUNS_DIR
    real_scandir = os.scandir

    def denied(path: Any) -> Any:
        if Path(path) == runs:
            raise PermissionError(13, "listing denied", str(path))
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", denied)
    record, problem = cli.last_record(tmp_path)
    assert record is None and problem is not None and "listing denied" in problem
    tick = _Tick()
    second, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is False and second["closed"] == []
    assert second["stops"][0].startswith("last run record unreadable: run records unreadable")
    assert cli.read_latch(tmp_path) is not None


def test_record_discovery_matches_glob_case_rule(tmp_path: Path) -> None:
    """PR #709 gate round 4 #1: ``last_record`` finds a record file exactly when
    ``Path.glob("*.jsonl")`` does, so on Windows an upper-case ``.JSONL`` holding an
    unresolved ``latch_missing`` record (no marker, no latch) makes the run dry."""
    runs = tmp_path / cli.RUNS_DIR
    runs.mkdir(parents=True)
    unresolved = {
        "run_id": "20261209T220000Z-709709aa",
        "started_at": _NOW.isoformat(),
        "stopped": True,
        "latch_missing": True,
    }
    (runs / "2026-12-09.JSONL").write_text(json.dumps(unresolved) + "\n", encoding="utf-8")
    globbed = list(runs.glob("*.jsonl"))
    if os.name == "nt":
        # Windows matches case-insensitively, so the record must be found there
        # (PR #709 gate round 5 advisory: the Windows-only test folded in here).
        assert globbed
    record, problem = cli.last_record(tmp_path)
    assert problem is None
    assert (record == unresolved) == bool(globbed)
    tick = _Tick()
    second, _ = _run(tick, tmp_path)
    assert tick.seen[0][1].enabled is (not globbed)
    if globbed:
        assert second["closed"] == [] and cli.read_latch(tmp_path) is not None


def test_run_passes_every_configured_repo_to_the_tick(tmp_path: Path) -> None:
    # msg-12597 S-2: the tick's foreign-repo check reads the config's owner/repo pairs.
    # Two projects, so forwarding only the first entry would fail (PR #715 gate advisory).
    config = parse_sweep_config(
        {
            "schema_version": 1,
            "projects": [
                {"project": _P, "owner": "SpirrowGames", "repo": _P},
                {"project": "spirrow-conclair", "owner": "OtherOrg", "repo": "Spirrow-Conclair"},
            ],
        }
    )
    tick = _Tick()
    _run(tick, tmp_path, enable=False, config=config)
    assert tick.seen[0][0].repos == frozenset(
        {("spirrowgames", _P), ("otherorg", "spirrow-conclair")}
    )
