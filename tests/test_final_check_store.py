"""Per-PR lock and sidecar I/O of the post-cap final check (T-pr-gate-cap-final-closure-check)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.naysayer import final_check as fc
from spirrow_mindwire.naysayer.final_check_store import (
    FinalCheckLockedError,
    FinalCheckStore,
    pr_lock_name,
)
from spirrow_mindwire.naysayer.review_outbox import ReviewOutbox, ReviewOutboxLockedError
from spirrow_mindwire.stall_ledger.lock import LedgerLock

pytestmark = pytest.mark.anyio

PR = "o/r#7"
C1 = "1" * 32
H1 = "a" * 40


async def _no_sleep(_s: float) -> None:
    return None


class _Clock:
    def __init__(self) -> None:
        self.t = 0.0

    def __call__(self) -> float:
        self.t += 1.0
        return self.t


def _store(tmp_path: Path, **kw: float) -> FinalCheckStore:
    (tmp_path / "pr-gate").mkdir(exist_ok=True)
    outbox = ReviewOutbox(
        tmp_path / "pr-gate" / "review-outbox.jsonl",
        durable_root=tmp_path,
        sleep=_no_sleep,
        monotonic=_Clock(),
        lock_timeout_s=kw.get("outbox_timeout", 3.0),
    )
    return FinalCheckStore(
        outbox, pr_lock_timeout_s=kw.get("pr_timeout", 3.0), sleep=_no_sleep, monotonic=_Clock()
    )


def test_pr_lock_name() -> None:
    assert pr_lock_name("SpirrowGames/spirrow-verimend#47") == "SpirrowGames__spirrow-verimend__47"
    assert pr_lock_name("a b/c:d#1") == "a_b__c_d__1"


async def test_append_and_read_round_trip(tmp_path: Path) -> None:
    store = _store(tmp_path)
    async with store.pr_lock(PR):
        await store.append(fc.claim_record(claim_id=C1, pr=PR, head_sha=H1))
        state = await store.append(
            fc.result_record(claim_id=C1, outcome=fc.OUTCOME_HUMAN, reasons=["not_fixed"], card={})
        )
    assert state.claims[C1].human_decided
    again = await store.read()
    assert again.claims[C1].result == fc.OUTCOME_HUMAN
    assert store.sidecar_path.name == "review-outbox.jsonl.final_check.jsonl"


async def test_missing_sidecar_reads_empty(tmp_path: Path) -> None:
    assert (await _store(tmp_path).read()).claims == {}


async def test_torn_sidecar_refused_and_not_appended(tmp_path: Path) -> None:
    store = _store(tmp_path)
    store.sidecar_path.write_bytes(b'{"v":1,"kind":"fc_claim"')
    with pytest.raises(fc.SidecarCorruptError):
        await store.read()
    with pytest.raises(fc.SidecarCorruptError):
        await store.append(fc.claim_record(claim_id=C1, pr=PR, head_sha=H1))
    assert store.sidecar_path.read_bytes() == b'{"v":1,"kind":"fc_claim"'


async def test_invalid_record_never_written(tmp_path: Path) -> None:
    store = _store(tmp_path)
    with pytest.raises(fc.SidecarCorruptError):
        await store.append(
            fc.result_record(claim_id=C1, outcome=fc.OUTCOME_HUMAN, reasons=[], card={})
        )
    assert not store.sidecar_path.exists()


async def test_lock_order_pr_then_outbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _store(tmp_path)
    pr_held: list[bool] = []
    real = store.outbox.locked

    def spy() -> Any:
        probe = LedgerLock(store.pr_lock_path(PR))
        got = probe.acquire({"probe": True})
        if got:
            probe.release({"released": True})
        pr_held.append(not got)
        return real()

    monkeypatch.setattr(store.outbox, "locked", spy)
    async with store.pr_lock(PR):
        await store.read()
    assert pr_held == [True]


async def test_pr_lock_refused_inside_outbox_lock(tmp_path: Path) -> None:
    store = _store(tmp_path)
    async with store._outbox_lock():
        with pytest.raises(RuntimeError, match="lock order"):
            async with store.pr_lock(PR):
                pass


async def test_pr_lock_held_elsewhere_times_out(tmp_path: Path) -> None:
    store = _store(tmp_path)
    other = LedgerLock(store.pr_lock_path(PR))
    assert other.acquire({"pid": 0})
    try:
        with pytest.raises(FinalCheckLockedError):
            async with store.pr_lock(PR):
                pass
        # Another PR's lock is independent.
        async with store.pr_lock("o/r#8"):
            pass
    finally:
        other.release()


async def test_sidecar_waits_on_outbox_lock(tmp_path: Path) -> None:
    store = _store(tmp_path)
    other = LedgerLock(store.outbox.lock_path)
    assert other.acquire({"pid": 0})
    try:
        with pytest.raises(ReviewOutboxLockedError):
            await store.read()
    finally:
        other.release()


def _outbox_bytes(event: str, review_id: int, head: str = H1) -> bytes:
    import json

    lines = [
        {"v": 1, "kind": "intent", "attempt_id": "a", "pr": PR, "head_sha": head,
         "event": event, "at": "t"},
        {"v": 1, "kind": "submitted", "attempt_id": "a", "review_id": review_id, "at": "t"},
    ]  # fmt: skip
    return b"".join(json.dumps(x).encode() + b"\n" for x in lines)


def test_verdict_recorded_matches_pr_head_event_and_review_id() -> None:
    from spirrow_mindwire.naysayer.final_check_store import verdict_recorded

    data = _outbox_bytes("REQUEST_CHANGES", 15)
    assert verdict_recorded(data, pr=PR, head_sha=H1, review_id="15")
    assert not verdict_recorded(data, pr=PR, head_sha=H1, review_id="16")
    assert not verdict_recorded(data, pr=PR, head_sha="b" * 40, review_id="15")
    assert not verdict_recorded(data, pr=PR, head_sha=H1, review_id=None)


def test_verdict_recorded_refuses_a_comment_on_the_same_head() -> None:
    from spirrow_mindwire.naysayer.final_check_store import verdict_recorded

    data = _outbox_bytes("COMMENT", 15)
    assert not verdict_recorded(data, pr=PR, head_sha=H1, review_id="15")
