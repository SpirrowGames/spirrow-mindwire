"""D-16ab driver and tick flow (T-stalled-pr-has-no-detector msg-4685 §4-§7 + amendments)."""

from __future__ import annotations

import asyncio
import io
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.stall_ledger.adapters import (
    ADAPTER_FORMAT_VERSION,
    MotionEvent,
    SourceResult,
    UnitObservation,
)
from spirrow_mindwire.stall_ledger.classifier import ClassifierInput
from spirrow_mindwire.stall_ledger.driver import (
    TickOutcome,
    TickPaths,
    run_tick,
)
from spirrow_mindwire.stall_ledger.heartbeat import FetchOutcome, SourceReport
from spirrow_mindwire.stall_ledger.model import Unit, UnitKind
from spirrow_mindwire.stall_ledger.store import new_record_json, write_clear_request

DAY1 = datetime(2026, 9, 1, 0, 0, tzinfo=UTC)
N = timedelta(hours=12)


# ── fakes ──────────────────────────────────────────────────────────────────────────────


@dataclass
class FakeAdapter:
    """One source. ``units`` maps identifier -> (needs_actor, motion, baseline)."""

    name: str = "fake"
    kind: UnitKind = UnitKind.PR
    units: dict[str, tuple[bool, tuple[MotionEvent, ...], datetime]] = field(default_factory=dict)
    outcome: FetchOutcome = FetchOutcome.OK
    unobservable: frozenset[str] = frozenset()
    on_fetch: Callable[[], object] | None = None
    klass_input: ClassifierInput = field(default_factory=ClassifierInput)

    def scope(self, unit: Unit) -> bool:
        return unit.kind == self.kind

    async def fetch(self) -> SourceResult:
        if self.on_fetch is not None:
            self.on_fetch()
        ok = self.outcome == FetchOutcome.OK
        obs = (
            tuple(
                UnitObservation(
                    unit=Unit(self.kind, ident),
                    needs_actor=needs,
                    n=N,
                    classifier_input=self.klass_input,
                    motion=motion,
                    baseline_at=baseline,
                )
                for ident, (needs, motion, baseline) in self.units.items()
            )
            if ok
            else ()
        )
        n_obs = len(obs)
        return SourceResult(
            report=SourceReport(
                name=self.name,
                fetch_outcome=self.outcome,
                examined=n_obs + len(self.unobservable),
                recognized=n_obs,
                unrecognized=len(self.unobservable),
                observed_format_version=ADAPTER_FORMAT_VERSION,
            ),
            observations=obs,
            unobservable=self.unobservable,
            complete=ok,
            scope=self.scope,
        )


def _tick(
    tmp_path: Path,
    adapters: list[Any],
    now: datetime,
    **kw: Any,
) -> TickOutcome:
    paths = TickPaths(state_dir=tmp_path / "state")
    return asyncio.run(
        run_tick(paths=paths, adapters=adapters, now=lambda: now, out=io.StringIO(), **kw)
    )


def _lines(outcome: TickOutcome, kind: str) -> list[dict[str, Any]]:
    return [line for line in outcome.lines if line["kind"] == kind]


def _store(tmp_path: Path) -> dict[str, Any]:
    data = json.loads((tmp_path / "state" / "stall-ledger.json").read_text(encoding="utf-8"))
    assert isinstance(data, dict)
    return data


def _review(rid: str, at: datetime) -> MotionEvent:
    return MotionEvent("review", rid, at)


# ── msg-4685 §7-2: motion_at_open / silence_hours (msg-4669 §1) ───────────────────────


def test_day1_day15_rule_b_silence_is_true_gap(tmp_path: Path) -> None:
    day15 = DAY1 + timedelta(days=14)
    a = FakeAdapter(units={"o/r#1": (True, (_review("r1", DAY1),), DAY1 - timedelta(days=1))})
    opened = _tick(tmp_path, [a], day15)
    [line] = _lines(opened, "open")
    assert line["motion_at_open"] == DAY1.isoformat()
    assert line["flags"] == ["epoch_unknown"]  # store was absent (first deploy)
    new_motion = day15 + timedelta(hours=2)
    a.units["o/r#1"] = (True, (_review("r1", DAY1), _review("r2", new_motion)), DAY1)
    closed = _tick(tmp_path, [a], day15 + timedelta(hours=3))
    [close] = _lines(closed, "close")
    assert close["rule"] == "b"
    assert close["silence_endpoint"] == "motion"
    assert close["silence_hours"] == pytest.approx(14 * 24 + 2)
    assert close["flags"] == ["epoch_unknown"]
    assert _store(tmp_path)["records"] == {}


def test_day1_day15_rule_a_silence_ends_now(tmp_path: Path) -> None:
    day15 = DAY1 + timedelta(days=14)
    a = FakeAdapter(units={"o/r#1": (True, (_review("r1", DAY1),), DAY1)})
    _tick(tmp_path, [a], day15)
    a.units["o/r#1"] = (False, (_review("r1", DAY1),), DAY1)
    closed = _tick(tmp_path, [a], day15 + timedelta(hours=2))
    [close] = _lines(closed, "close")
    assert close["rule"] == "a"
    assert close["silence_endpoint"] == "now"
    assert close["silence_hours"] == pytest.approx(14 * 24 + 2)
    assert close["age"] == pytest.approx(2.0)


def test_unit_missing_from_complete_listing_closes_rule_a(tmp_path: Path) -> None:
    a = FakeAdapter(units={"o/r#1": (True, (), DAY1)})
    _tick(tmp_path, [a], DAY1 + timedelta(days=2))
    a.units = {}
    closed = _tick(tmp_path, [a], DAY1 + timedelta(days=3))
    assert [c["rule"] for c in _lines(closed, "close")] == ["a"]


def test_failed_or_unobservable_source_closes_nothing(tmp_path: Path) -> None:
    a = FakeAdapter(units={"o/r#1": (True, (), DAY1), "o/r#2": (True, (), DAY1)})
    _tick(tmp_path, [a], DAY1 + timedelta(days=2))
    a.outcome = FetchOutcome.HTTP_ERROR
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=3))
    assert _lines(out, "close") == []
    [hb] = _lines(out, "heartbeat")
    assert hb["state"] == "ingest_failure"
    a.outcome = FetchOutcome.OK
    a.units = {"o/r#1": (True, (), DAY1)}
    a.unobservable = frozenset({"pr:o/r#2"})
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=4))
    assert _lines(out, "close") == []
    assert sorted(_store(tmp_path)["records"]) == ["pr:o/r#1", "pr:o/r#2"]


# ── T-unified-stop-watchdog msg-10651: an untrusted open fetches nothing ─────────────


def test_untrusted_open_is_epoch_unknown_only(tmp_path: Path) -> None:
    """Store absent: every open is ``epoch_unknown`` and nothing more (no remedy marker read)."""
    motion = (
        _review("r1", DAY1),
        MotionEvent("chatroom_msg", "msg-9", DAY1 + timedelta(minutes=1)),
        MotionEvent("label", "l1", DAY1 + timedelta(minutes=2)),
    )
    a = FakeAdapter(units={"o/r#1": (True, motion, DAY1)})
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=1))
    [line] = _lines(out, "open")
    assert line["flags"] == ["epoch_unknown"]
    assert "marker_reason" not in line and "marker_pending" not in line
    assert line["motion_at_open"] == (DAY1 + timedelta(minutes=2)).isoformat()
    [rec] = _store(tmp_path)["records"].values()
    assert set(rec["evidence"]) == {"motion_at_open"}
    assert rec["remedy_attempts"] == []
    a.units = {f"o/r#{i}": (True, (_review(f"r{i}", DAY1),), DAY1) for i in range(2, 5)}
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=2))
    assert len(_lines(out, "open")) == 3
    assert all(line["flags"] == [] for line in _lines(out, "open"))  # store present


def test_quarantined_unit_reopens_epoch_unknown(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    bad = new_record_json(
        unit=Unit(UnitKind.PR, "o/r#9"),
        now=DAY1,
        klass="unclassified",
        flags=[],
        motion_at_open=DAY1,
    )
    (state / "stall-ledger.json").write_text(
        json.dumps({"schema_version": "1.0", "records": {"pr:o/r#1": bad}}), encoding="utf-8"
    )
    a = FakeAdapter(units={"o/r#1": (True, (_review("r1", DAY1),), DAY1)})
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=2))
    assert [q["reason"] for q in _lines(out, "record_quarantined")] == ["key_mismatch"]
    [line] = _lines(out, "open")
    assert line["flags"] == ["epoch_unknown"]
    [hb] = _lines(out, "heartbeat")
    assert hb["quarantined_records"] == 1
    assert _store(tmp_path)["quarantined_records"]["pr:o/r#1"]["count"] == 1


# ── msg-4687 §5: rollback case ────────────────────────────────────────────────────────


def test_rollback_store_with_remedy_attempts_does_not_false_close(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    epoch = DAY1
    review_x = epoch + timedelta(days=14)
    rec = new_record_json(
        unit=Unit(UnitKind.PR, "o/r#1"),
        now=epoch,
        klass="unclassified",
        flags=[],
        motion_at_open=epoch - N * 2,
    )
    rec["remedy_attempts"] = [
        {
            "at": (review_x - timedelta(minutes=1)).isoformat(),
            "kind": "gate-refire",
            "head_sha": "abc",
            "state": "completed",
            "emitted_event_ids": {"github_review_ids": ["review-X"], "chatroom_msg_ids": []},
            "outcome": "no-state-change",
            "flags": [],
        }
    ]
    rec["ladder_stage"] = "second"
    (state / "stall-ledger.json").write_text(
        json.dumps({"schema_version": "1.0", "records": {"pr:o/r#1": rec}}), encoding="utf-8"
    )
    a = FakeAdapter(units={"o/r#1": (True, (_review("review-X", review_x),), epoch - N * 3)})
    out = _tick(tmp_path, [a], review_x + timedelta(hours=1))
    assert _lines(out, "close") == []
    written = _store(tmp_path)["records"]["pr:o/r#1"]
    assert written["remedy_attempts"] == rec["remedy_attempts"]
    assert written["ladder_stage"] == "second"


def _pre_removal_record(epoch: datetime) -> dict[str, Any]:
    """A record in the exact shape the pre-removal code wrote (empty ``remedy_attempts``)."""
    return new_record_json(
        unit=Unit(UnitKind.PR, "o/r#2"),
        now=epoch,
        klass="unclassified",
        flags=[],
        motion_at_open=epoch - N * 2,
    )


def test_legacy_remedy_fields_load_and_survive(tmp_path: Path) -> None:
    """A record written by the remedy-marker code loads VALID and keeps its legacy keys.

    ``origin_unknown`` and ``evidence.marker_*`` are ignored: the record is not quarantined,
    the stored values are written back unchanged, and motion still closes it.
    """
    state = tmp_path / "state"
    state.mkdir()
    epoch = DAY1
    rec = new_record_json(
        unit=Unit(UnitKind.PR, "o/r#1"),
        now=epoch,
        klass="unclassified",
        flags=["epoch_unknown", "origin_unknown"],
        motion_at_open=epoch - N * 2,
        evidence={"marker_pending": True, "marker_reason": "budget"},
    )
    rec["ladder_stage"] = "second"
    (state / "stall-ledger.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "records": {"pr:o/r#1": rec, "pr:o/r#2": _pre_removal_record(epoch)},
            }
        ),
        encoding="utf-8",
    )
    a = FakeAdapter(units={"o/r#1": (True, (), epoch - N * 3), "o/r#2": (True, (), epoch - N * 3)})
    out = _tick(tmp_path, [a], epoch + timedelta(hours=1))
    [hb] = _lines(out, "heartbeat")
    assert hb["store"] == "valid"
    assert hb["quarantined_records"] == 0
    assert _lines(out, "record_quarantined") == [] and _lines(out, "close") == []
    written = _store(tmp_path)["records"]["pr:o/r#1"]
    assert written["remedy_attempts"] == rec["remedy_attempts"]
    assert written["flags"] == ["epoch_unknown", "origin_unknown"]
    assert written["evidence"]["marker_pending"] is True
    assert written["evidence"]["marker_reason"] == "budget"
    assert written["ladder_stage"] == "second"

    a.units["o/r#1"] = (True, (_review("review-X", epoch + timedelta(hours=2)),), epoch - N * 3)
    out = _tick(tmp_path, [a], epoch + timedelta(hours=3))
    assert [c["record_id"].split("@")[0] for c in _lines(out, "close")] == ["pr:o/r#1"]


# ── msg-4689 §2-4 / msg-4691: halted evaluation ───────────────────────────────────────


@pytest.mark.parametrize(
    ("version", "store_value"),
    [("2.0", "version_ahead"), ("bogus", "version_unrecognized")],
)
def test_halted_heartbeat_says_so_and_writes_nothing(
    tmp_path: Path, version: str, store_value: str
) -> None:
    state = tmp_path / "state"
    state.mkdir()
    path = state / "stall-ledger.json"
    blob = json.dumps({"schema_version": version, "records": {}}).encode()
    path.write_bytes(blob)
    write_clear_request(state / "stall-ledger.requests", "k", "op", DAY1)
    a = FakeAdapter(units={"o/r#1": (True, (), DAY1)})
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=3))
    [hb] = _lines(out, "heartbeat")
    assert hb["store"] == store_value
    assert hb["evaluated"] is False
    assert _lines(out, "open") == [] and _lines(out, "close") == []
    assert path.read_bytes() == blob
    assert len(list((state / "stall-ledger.requests").glob("clear-*.json"))) == 1


# ── heartbeat line ────────────────────────────────────────────────────────────────────


def test_heartbeat_line_fields(tmp_path: Path) -> None:
    a = FakeAdapter(units={"o/r#1": (True, (), DAY1)})
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=1))
    [hb] = _lines(out, "heartbeat")
    assert hb["store"] == "absent"
    assert hb["evaluated"] is True
    assert hb["state"] == "healthy"
    assert hb["stalls"] == ["pr:o/r#1"]
    assert hb["quarantined_records"] == 0
    assert hb["quarantine_repeats"] == 0
    assert hb["sources"][0]["name"] == "fake"
    # Removed with the remedy marker (T-unified-stop-watchdog msg-10651): nothing read them.
    assert "pending_markers" not in hb and "deferred_fetches" not in hb
    assert hb["budget_exhausted"] is False
    assert _lines(out, "store_absent")
    # second tick: store valid, no store_absent line
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=1, hours=1))
    assert _lines(out, "heartbeat")[0]["store"] == "valid"
    assert not _lines(out, "store_absent")


def test_reclassify_appends_class_history(tmp_path: Path) -> None:
    a = FakeAdapter(units={"o/r#1": (True, (), DAY1)})
    _tick(tmp_path, [a], DAY1 + timedelta(days=1))
    a.klass_input = ClassifierInput(is_externally_blocked=True)
    _tick(tmp_path, [a], DAY1 + timedelta(days=1, hours=1))
    rec = _store(tmp_path)["records"]["pr:o/r#1"]
    assert rec["klass"] == "externally-blocked"
    assert [h["klass"] for h in rec["class_history"]] == ["unclassified", "externally-blocked"]


# ── msg-4697 §3: record_quarantined only once, repeats on heartbeat ───────────────────


def test_record_quarantined_logged_once_repeats_counted(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    path = state / "stall-ledger.json"
    bad = {"unit": {"kind": "pr", "identifier": "o/r#1"}}
    a = FakeAdapter()
    path.write_text(json.dumps({"schema_version": "1.0", "records": {"pr:o/r#1": bad}}))
    first = _tick(tmp_path, [a], DAY1)
    assert len(_lines(first, "record_quarantined")) == 1
    assert _lines(first, "heartbeat")[0]["quarantine_repeats"] == 0
    data = _store(tmp_path)
    data["records"]["pr:o/r#1"] = bad  # another writer re-corrupts it
    path.write_text(json.dumps(data))
    second = _tick(tmp_path, [a], DAY1 + timedelta(hours=1))
    assert _lines(second, "record_quarantined") == []
    assert _lines(second, "heartbeat")[0]["quarantine_repeats"] == 1
    assert _store(tmp_path)["quarantined_records"]["pr:o/r#1"]["count"] == 2


# ── msg-4699 §5: clear requests through the tick ──────────────────────────────────────


def _seed_quarantine(tmp_path: Path) -> Path:
    state = tmp_path / "state"
    state.mkdir(exist_ok=True)
    q = {"pr:o/r#1": {"reason": "key_mismatch", "count": 1, "first_raw": {}, "last_raw": {}}}
    (state / "stall-ledger.json").write_text(
        json.dumps({"schema_version": "1.0", "records": {}, "quarantined_records": q})
    )
    return state


def test_clear_during_tick_fetch_is_applied_and_tick_updates_kept(tmp_path: Path) -> None:
    state = _seed_quarantine(tmp_path)
    a = FakeAdapter(
        units={"o/r#2": (True, (), DAY1)},
        on_fetch=lambda: write_clear_request(
            state / "stall-ledger.requests", "pr:o/r#1", "op", DAY1
        ),
    )
    out = _tick(tmp_path, [a], DAY1 + timedelta(days=1))
    data = _store(tmp_path)
    assert data["quarantined_records"] == {}
    assert list(data["records"]) == ["pr:o/r#2"]
    assert [c["kind"] for c in out.lines if "clear" in c["kind"]] == ["quarantine_cleared"]
    assert not list((state / "stall-ledger.requests").glob("clear-*.json"))


def test_crash_between_store_write_and_request_delete_is_idempotent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = _seed_quarantine(tmp_path)
    write_clear_request(state / "stall-ledger.requests", "pr:o/r#1", "op", DAY1)
    a = FakeAdapter()

    def crash(self: Path, missing_ok: bool = False) -> None:
        raise KeyboardInterrupt("killed after the store write")

    monkeypatch.setattr(Path, "unlink", crash)
    with pytest.raises(KeyboardInterrupt):
        _tick(tmp_path, [a], DAY1)
    monkeypatch.undo()
    after_crash = _store(tmp_path)
    assert after_crash["quarantined_records"] == {}
    out = _tick(tmp_path, [a], DAY1 + timedelta(minutes=5))
    assert [c["kind"] for c in out.lines if "clear" in c["kind"]] == ["clear_request_noop"]
    assert _store(tmp_path) == after_crash


# ── msg-4701 §5 (kept by msg-4703): deadline ──────────────────────────────────────────


def test_deadline_abort_writes_nothing_and_keeps_requests(tmp_path: Path) -> None:
    state = _seed_quarantine(tmp_path)
    before = (state / "stall-ledger.json").read_bytes()
    write_clear_request(state / "stall-ledger.requests", "pr:o/r#1", "op", DAY1)
    ticks = iter([0.0, 10_000.0])
    a = FakeAdapter(units={"o/r#2": (True, (), DAY1)})
    paths = TickPaths(state_dir=state)
    out = asyncio.run(
        run_tick(
            paths=paths,
            adapters=[a],
            now=lambda: DAY1 + timedelta(days=1),
            monotonic=lambda: next(ticks),
            t_tick_max=timedelta(minutes=10),
            out=io.StringIO(),
        )
    )
    assert out.aborted == "deadline"
    [hb] = _lines(out, "heartbeat")
    assert hb["tick_aborted"] == "deadline" and hb["evaluated"] is False
    assert (state / "stall-ledger.json").read_bytes() == before
    assert len(list((state / "stall-ledger.requests").glob("clear-*.json"))) == 1
    assert not [c for c in out.lines if "clear" in c["kind"]]
    # PR-gate #361 @ f303068 objection 1: nothing that reports a store change may be
    # logged by a tick whose store write never happened.
    assert [line["kind"] for line in out.lines] == ["heartbeat"]
    assert hb["stalls"] == []


def test_deadline_abort_says_nothing_then_the_next_tick_says_it_once(tmp_path: Path) -> None:
    """Objection 1, positive side: the open the aborted tick computed is reported by
    the tick that actually persists it -- exactly once, not twice."""
    a = FakeAdapter(units={"o/r#1": (True, (), DAY1)})
    ticks = iter([0.0, 10_000.0])
    paths = TickPaths(state_dir=tmp_path / "state")
    aborted = asyncio.run(
        run_tick(
            paths=paths,
            adapters=[a],
            now=lambda: DAY1 + timedelta(days=2),
            monotonic=lambda: next(ticks),
            t_tick_max=timedelta(minutes=10),
            out=io.StringIO(),
        )
    )
    assert aborted.aborted == "deadline"
    assert _lines(aborted, "open") == []
    landed = _tick(tmp_path, [a], DAY1 + timedelta(days=2, minutes=5))
    assert [o["unit"] for o in _lines(landed, "open")] == ["pr:o/r#1"]


def test_deadline_abort_does_not_report_a_record_quarantine(tmp_path: Path) -> None:
    state = tmp_path / "state"
    state.mkdir()
    (state / "stall-ledger.json").write_text(
        json.dumps({"schema_version": "1.0", "records": {"pr:o/r#1": {"unit": "bogus"}}}),
        encoding="utf-8",
    )
    ticks = iter([0.0, 10_000.0])
    out = asyncio.run(
        run_tick(
            paths=TickPaths(state_dir=state),
            adapters=[FakeAdapter()],
            now=lambda: DAY1,
            monotonic=lambda: next(ticks),
            t_tick_max=timedelta(minutes=10),
            out=io.StringIO(),
        )
    )
    assert out.aborted == "deadline"
    assert _lines(out, "record_quarantined") == []
    landed = _tick(tmp_path, [FakeAdapter()], DAY1)
    assert len(_lines(landed, "record_quarantined")) == 1


def test_invalid_clear_request_is_reported_once_and_moved_aside(tmp_path: Path) -> None:
    """PR-gate #361 @ f303068 objection 2: an unparseable request must not be re-read
    and re-logged on every tick forever. It is renamed (never deleted), once."""
    req_dir = tmp_path / "state" / "stall-ledger.requests"
    req_dir.mkdir(parents=True)
    bad = req_dir / "clear-20260901T000000Z-bad.json"
    bad.write_text("{not json", encoding="utf-8")
    first = _tick(tmp_path, [FakeAdapter()], DAY1)
    [line] = _lines(first, "clear_request_invalid")
    assert line["path"] == str(bad)
    assert line["moved_to"] == str(bad) + ".invalid"
    assert not bad.exists()
    assert (req_dir / (bad.name + ".invalid")).read_text(encoding="utf-8") == "{not json"
    second = _tick(tmp_path, [FakeAdapter()], DAY1 + timedelta(minutes=5))
    assert _lines(second, "clear_request_invalid") == []


def test_invalid_clear_request_is_untouched_by_an_aborted_tick(tmp_path: Path) -> None:
    req_dir = tmp_path / "state" / "stall-ledger.requests"
    req_dir.mkdir(parents=True)
    bad = req_dir / "clear-20260901T000000Z-bad.json"
    bad.write_text("[]", encoding="utf-8")
    ticks = iter([0.0, 10_000.0])
    out = asyncio.run(
        run_tick(
            paths=TickPaths(state_dir=tmp_path / "state"),
            adapters=[FakeAdapter()],
            now=lambda: DAY1,
            monotonic=lambda: next(ticks),
            t_tick_max=timedelta(minutes=10),
            out=io.StringIO(),
        )
    )
    assert out.aborted == "deadline"
    assert bad.exists()
    assert _lines(out, "clear_request_invalid") == []
