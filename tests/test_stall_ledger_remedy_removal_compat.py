"""Store compatibility across the remedy-marker removal (T-unified-stop-watchdog msg-10651).

A store that loads CORRUPT re-opens every record as untrusted, which notifies every stop again.
So both directions are pinned here:

* forward -- this code loads a store written by the code before the removal (records with
  ``remedy_attempts``, ``origin_unknown``, ``evidence.marker_*``) as VALID, quarantines
  nothing, and writes the legacy values back unchanged;
* rollback -- every record this code creates, and every legacy record the code before the
  removal already accepted, still passes that code's record check (``store.record_from_json``
  at ``origin/main`` 75e0c94), copied below as :func:`_pre_removal_check`. That check
  REQUIRES ``remedy_attempts`` to be a list, which is why
  :func:`~spirrow_mindwire.stall_ledger.store.new_record_json` still writes ``[]``.

  This is narrower than "every record this code writes". The loader now also accepts a
  record whose ``remedy_attempts`` is absent or not a list, since the field is ignored, and
  writes such a record back unchanged. The code before the removal rejects it. Such a
  record is never created here; it can only be carried over from input that the code before
  the removal already rejected, so a rollback sees no record rejected that it accepted before.
"""

from __future__ import annotations

import asyncio
import io
import json
from dataclasses import dataclass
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
from spirrow_mindwire.stall_ledger.driver import TickPaths, run_tick
from spirrow_mindwire.stall_ledger.heartbeat import FetchOutcome, SourceReport
from spirrow_mindwire.stall_ledger.model import Unit, UnitKind
from spirrow_mindwire.stall_ledger.store import (
    StoreStatus,
    load_store,
    new_record_json,
    save_store,
)

NOW = datetime(2026, 12, 4, 12, 0, tzinfo=UTC)
N = timedelta(hours=6)

# ── the record check before the removal (origin/main 75e0c94, store.py 5b + 5c) ──────────
#
# Copied rule for rule; only the dataclass construction is dropped. ``RemedyState`` values
# were ``in-flight`` / ``completed`` / ``id-lost``; ``UnitKind`` values are unchanged.

_PRE_REMOVAL_REMEDY_STATES = {"in-flight", "completed", "id-lost"}
_PRE_REMOVAL_UNIT_KINDS = {"pr", "thread", "quarantine", "conductor"}


class _InvalidError(ValueError):
    pass


def _iso(raw: object) -> None:
    if not isinstance(raw, str):
        raise _InvalidError("iso")
    value = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if value.tzinfo is None:
        raise _InvalidError("naive")


def _require(raw: dict[str, Any], name: str, kind: type | tuple[type, ...]) -> Any:
    if name not in raw:
        raise _InvalidError(f"missing_field:{name}")
    if not isinstance(raw[name], kind):
        raise _InvalidError(f"wrong_type:{name}")
    return raw[name]


def _str_list(value: object) -> None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise _InvalidError("str_list")


def _pre_removal_attempt(raw: object) -> None:
    if not isinstance(raw, dict):
        raise _InvalidError("wrong_type:remedy_attempts")
    _iso(raw.get("at"))
    state = raw.get("state")
    if not isinstance(state, str) or state not in _PRE_REMOVAL_REMEDY_STATES:
        raise _InvalidError("wrong_type:remedy_attempts")
    ids = raw.get("emitted_event_ids")
    if not isinstance(ids, dict):
        raise _InvalidError("wrong_type:remedy_attempts")
    _str_list(ids.get("github_review_ids", []))
    _str_list(ids.get("chatroom_msg_ids", []))


def _pre_removal_check(key: str, raw: object) -> None:
    """Raise :class:`_InvalidError` exactly where the pre-removal ``record_from_json`` raised."""
    if not isinstance(raw, dict):
        raise _InvalidError("wrong_type:record")
    unit = _require(raw, "unit", dict)
    kind, identifier = unit.get("kind"), unit.get("identifier")
    if not isinstance(kind, str) or not isinstance(identifier, str):
        raise _InvalidError("wrong_type:unit")
    if kind not in _PRE_REMOVAL_UNIT_KINDS:
        raise _InvalidError("wrong_type:unit.kind")
    _iso(raw.get("stall_epoch_start"))
    _iso(raw.get("condition_first_seen_at"))
    _require(raw, "klass", str)
    for entry in _require(raw, "class_history", list):
        if not isinstance(entry, dict) or not isinstance(entry.get("klass"), str):
            raise _InvalidError("wrong_type:class_history")
        _iso(entry.get("at"))
    for attempt in _require(raw, "remedy_attempts", list):
        _pre_removal_attempt(attempt)
    _require(raw, "ladder_stage", str)
    _str_list(_require(raw, "flags", list))
    evidence = _require(raw, "evidence", dict)
    if "motion_at_open" not in evidence:
        raise _InvalidError("missing_field:evidence.motion_at_open")
    _iso(evidence["motion_at_open"])
    if f"{kind}:{identifier}" != key:
        raise _InvalidError("key_mismatch")


# ── a source for real ticks ─────────────────────────────────────────────────────────────


@dataclass
class _Source:
    units: dict[str, tuple[tuple[MotionEvent, ...], str]]
    name: str = "fake"

    def scope(self, unit: Unit) -> bool:
        return unit.kind == UnitKind.PR

    async def fetch(self) -> SourceResult:
        obs = tuple(
            UnitObservation(
                unit=Unit(UnitKind.PR, ident),
                needs_actor=True,
                n=N,
                classifier_input=ClassifierInput(),
                motion=motion,
                baseline_at=NOW - timedelta(days=3),
                note=note,
            )
            for ident, (motion, note) in self.units.items()
        )
        return SourceResult(
            report=SourceReport(
                name=self.name,
                fetch_outcome=FetchOutcome.OK,
                examined=len(obs),
                recognized=len(obs),
                unrecognized=0,
                observed_format_version=ADAPTER_FORMAT_VERSION,
            ),
            observations=obs,
            unobservable=frozenset(),
            complete=True,
            scope=self.scope,
        )


def _tick(state: Path, source: _Source, now: datetime) -> list[dict[str, Any]]:
    outcome = asyncio.run(
        run_tick(
            paths=TickPaths(state_dir=state),
            adapters=[source],
            now=lambda: now,
            out=io.StringIO(),
        )
    )
    return outcome.lines


def _records(state: Path) -> dict[str, Any]:
    data = json.loads((state / "stall-ledger.json").read_text(encoding="utf-8"))
    records = data["records"]
    assert isinstance(records, dict)
    return records


def _legacy_record(identifier: str, **over: Any) -> dict[str, Any]:
    raw = new_record_json(
        unit=Unit(UnitKind.PR, identifier),
        now=NOW - timedelta(days=1),
        klass="unclassified",
        flags=[],
        motion_at_open=NOW - timedelta(days=2),
    )
    raw.update(over)
    return raw


# ── rollback: the pre-removal check accepts what this code writes ───────────────────────


def test_pre_removal_check_requires_remedy_attempts() -> None:
    """The copied check is strict where the old code was, so the next test proves something."""
    good = _legacy_record("o/r#1")
    _pre_removal_check("pr:o/r#1", good)
    without = {k: v for k, v in good.items() if k != "remedy_attempts"}
    with pytest.raises(_InvalidError, match="missing_field:remedy_attempts"):
        _pre_removal_check("pr:o/r#1", without)


def test_every_record_this_code_writes_passes_the_pre_removal_check(tmp_path: Path) -> None:
    state = tmp_path / "state"
    review = (MotionEvent("review", "r1", NOW - timedelta(days=2)),)
    # Tick 1: store absent -> untrusted opens (epoch_unknown), with and without a note.
    source = _Source(units={"o/r#1": (review, "pr_no_verdict"), "o/r#2": ((), "")})
    _tick(state, source, NOW)
    # Tick 2: store valid -> a trusted open, a reclassify / note refresh on the others.
    source.units["o/r#3"] = ((), "pr_draft")
    source.units["o/r#2"] = ((), "pr_dirty")
    _tick(state, source, NOW + timedelta(hours=1))
    records = _records(state)
    assert sorted(records) == ["pr:o/r#1", "pr:o/r#2", "pr:o/r#3"]
    assert records["pr:o/r#1"]["flags"] == ["epoch_unknown"]
    assert records["pr:o/r#3"]["flags"] == []
    for key, raw in records.items():
        assert raw["remedy_attempts"] == []
        _pre_removal_check(key, raw)


# ── forward: this code loads what the pre-removal code wrote ───────────────────────────


def test_pre_removal_store_loads_valid_and_keeps_legacy_fields(tmp_path: Path) -> None:
    attempt = {
        "at": (NOW - timedelta(hours=3)).isoformat(),
        "kind": "gate-refire",
        "head_sha": "abc",
        "state": "id-lost",
        "emitted_event_ids": {"github_review_ids": [], "chatroom_msg_ids": ["msg-1"]},
        "outcome": "unknown",
        "flags": [],
    }
    records = {
        # The shape production holds (2026-12-04): empty attempts, epoch_unknown, a note.
        "pr:o/r#1": _legacy_record(
            "o/r#1",
            flags=["epoch_unknown"],
            evidence={"motion_at_open": (NOW - timedelta(days=2)).isoformat(), "note": "x"},
        ),
        # Everything the removed code could have written on an untrusted open.
        "pr:o/r#2": _legacy_record(
            "o/r#2",
            flags=["epoch_unknown", "origin_unknown"],
            evidence={
                "motion_at_open": (NOW - timedelta(days=2)).isoformat(),
                "marker_pending": True,
                "marker_reason": "budget",
            },
        ),
        # An attempt in the never-used writer format.
        "pr:o/r#3": _legacy_record("o/r#3", remedy_attempts=[attempt]),
    }
    for key, raw in records.items():
        _pre_removal_check(key, raw)  # really is a pre-removal record
    path = tmp_path / "stall-ledger.json"
    data = {"schema_version": "1.0", "records": records, "quarantined_records": {}}
    path.write_text(json.dumps(data), encoding="utf-8")
    before = json.loads(path.read_text(encoding="utf-8"))

    loaded = load_store(path, NOW)
    assert loaded.status == StoreStatus.VALID
    assert loaded.quarantine_events == []
    assert sorted(loaded.records) == sorted(records)
    assert loaded.records["pr:o/r#2"].flags == ["epoch_unknown", "origin_unknown"]
    assert loaded.envelope is not None
    save_store(path, loaded.envelope)
    assert json.loads(path.read_text(encoding="utf-8")) == before


@pytest.mark.parametrize("value", [None, "x", {"a": 1}, [1, 2]], ids=str)
def test_remedy_attempts_is_not_validated_any_more(tmp_path: Path, value: object) -> None:
    """Nothing reads ``remedy_attempts``, so no value of it (or its absence) can quarantine
    a record and push it back to an untrusted re-open."""
    path = tmp_path / "stall-ledger.json"
    rec = _legacy_record("o/r#1", remedy_attempts=value)
    if value is None:
        del rec["remedy_attempts"]
    path.write_text(
        json.dumps({"schema_version": "1.0", "records": {"pr:o/r#1": rec}}), encoding="utf-8"
    )
    loaded = load_store(path, NOW)
    assert loaded.status == StoreStatus.VALID
    assert loaded.quarantine_events == []
    assert list(loaded.records) == ["pr:o/r#1"]
