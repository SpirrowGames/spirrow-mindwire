"""The Conductor's park timers and local state file (ADR-2026-10-09-23 §2.1 D11, §2.2)."""

from __future__ import annotations

from pathlib import Path

import pytest

from spirrow_mindwire.executor_pool import (
    Dispatch,
    Executor,
    ExecutorStateStore,
    ThreadExecState,
    Wait,
    advance_timers,
)

E = Executor(
    name="sg-proof-dev-01",
    transport="remote",
    capabilities=frozenset({"ue"}),
    slots=1,
    projects=frozenset({"p"}),
)
LIMITS = {"offline_park_after_s": 100.0, "version_match_park_after_s": 50.0}
MISMATCH = Wait(reason="no_version_match", detail="実行機バージョン不一致: 手元 a / 依頼 b")
BUSY = Wait(reason="busy", detail="full")
OFFLINE = Wait(reason="offline", detail="実行機オフライン: sg-proof-dev-01")


def test_version_mismatch_parks_only_after_the_limit() -> None:
    st, park = advance_timers(ThreadExecState(), MISMATCH, now=0.0, **LIMITS)
    assert st.no_match_since == 0.0 and park is None
    st, park = advance_timers(st, MISMATCH, now=50.0, **LIMITS)
    assert park is None
    st, park = advance_timers(st, MISMATCH, now=50.5, **LIMITS)
    assert park is not None and park.code == "executor.version_mismatch"
    assert "手元 a / 依頼 b" in park.reason


def test_busy_with_a_matching_executor_never_parks_and_resets_the_clock() -> None:
    st, _ = advance_timers(ThreadExecState(), MISMATCH, now=0.0, **LIMITS)
    st, park = advance_timers(st, BUSY, now=10_000.0, **LIMITS)
    assert park is None and st.no_match_since is None
    st, park = advance_timers(st, MISMATCH, now=10_001.0, **LIMITS)
    assert park is None and st.no_match_since == 10_001.0


def test_offline_parks_after_offline_limit() -> None:
    st, park = advance_timers(ThreadExecState(), OFFLINE, now=0.0, **LIMITS)
    assert st.offline_since == 0.0 and park is None
    _, park = advance_timers(st, OFFLINE, now=100.1, **LIMITS)
    assert park is not None and park.code == "executor.offline"


def test_remote_disabled_parks_with_its_own_code() -> None:
    w = Wait(reason="remote_disabled", detail="remote 無効: Conductor にタグなし")
    st, _ = advance_timers(ThreadExecState(), w, now=0.0, **LIMITS)
    _, park = advance_timers(st, w, now=101.0, **LIMITS)
    assert park is not None and park.code == "executor.remote_disabled"


def test_dispatch_clears_timers_and_records_last_executor() -> None:
    st = ThreadExecState(no_match_since=1.0, offline_since=2.0)
    st, park = advance_timers(st, Dispatch(executor=E), now=3.0, **LIMITS)
    assert park is None
    assert st == ThreadExecState(last_executor=E.name)


def test_explicit_wait_without_limits_is_a_wiring_fault() -> None:
    with pytest.raises(ValueError, match="required"):
        advance_timers(
            ThreadExecState(),
            OFFLINE,
            now=0.0,
            offline_park_after_s=None,
            version_match_park_after_s=None,
        )


def test_store_round_trip_and_missing_file_is_empty(tmp_path: Path) -> None:
    store = ExecutorStateStore(tmp_path / "state")
    assert store.load() == {}
    data = {
        "T-a": ThreadExecState(stranded_sha="abc", stranded_on=E.name),
        "T-empty": ThreadExecState(),
    }
    store.save(data)
    assert store.load() == {"T-a": data["T-a"]}


def test_store_refuses_unknown_version(tmp_path: Path) -> None:
    store = ExecutorStateStore(tmp_path)
    store.path.write_text('{"version": 2, "threads": {}}', "utf-8")
    with pytest.raises(ValueError, match="unsupported"):
        store.load()
