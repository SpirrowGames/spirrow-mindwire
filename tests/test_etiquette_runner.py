"""D-3c' deadline, D-3c''' task collection (A27) and the 30 s notification.

Thread T-question-etiquette-obligations-and-jev: Bohr msg-12903, msg-12905, msg-12907, msg-12909;
Einstein msg-12910 (A27). Deadlines are scaled down; the structure is what is under test.
"""

from __future__ import annotations

import asyncio
import json
import time
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt
from spirrow_mindwire.decider.etiquette_runner import (
    RECOVERY_STEPS,
    DeliverySignal,
    EtiquetteRunner,
)
from spirrow_mindwire.decider.etiquette_verdict import EtiquetteVerdict

CANON = "## 5. トレードオフを聞くとき\n"
ASK = "フレーム数か実時間か"
GOOD = {"backend": "light", "backend_type": "vllm"}


def _response(lexora: Any = GOOD, verdict: str = "conforms") -> dict[str, Any]:
    content = json.dumps({"verdict": verdict, "requirement": "", "span": ""})
    out: dict[str, Any] = {"choices": [{"message": {"content": content}}]}
    if lexora is not None:
        out["lexora"] = lexora
    return out


class Notes:
    def __init__(self, hang: bool = False) -> None:
        self.sent: list[str] = []
        self.hang = hang

    async def __call__(self, text: str) -> None:
        if self.hang:
            await asyncio.sleep(3600)
        self.sent.append(text)


def _runner(tmp_path: Path, notes: Notes, deadline: float = 0.2) -> EtiquetteRunner:
    halt = EtiquetteHalt(tmp_path / "state" / "etiquette_halt.json")
    return EtiquetteRunner(halt=halt, notify=notes, deadline_s=deadline, notify_timeout_s=0.1)


async def _run(r: EtiquetteRunner, infer: Any) -> Any:
    return await r.run(infer, tier="light", canonical_text=CANON, ask=ASK)


def test_in_time_conforming_reply_is_usable(tmp_path: Path) -> None:
    async def main() -> None:
        r = _runner(tmp_path, Notes())

        async def infer() -> dict[str, Any]:
            return _response()

        out = await _run(r, infer)
        assert out.usable and out.reply is not None
        assert out.reply.verdict is EtiquetteVerdict.CONFORMS
        await asyncio.sleep(0)
        assert r.pending_tasks == 0

    asyncio.run(main())


def test_deadline_returns_without_waiting_for_cancel(tmp_path: Path) -> None:
    """A stub that ignores cancellation: run() still returns at the deadline."""

    async def main() -> None:
        r = _runner(tmp_path, Notes(), deadline=0.1)
        release = asyncio.Event()

        async def stubborn() -> dict[str, Any]:
            while not release.is_set():
                try:
                    await asyncio.sleep(0.05)
                except asyncio.CancelledError:
                    continue  # refuses to be cancelled
            return _response(verdict="violates")

        t0 = time.monotonic()
        out = await _run(r, stubborn)
        assert time.monotonic() - t0 < 0.5
        assert out.deadline_passed and not out.usable
        assert r.inference_in_flight  # cap: next inference must not start
        release.set()
        await asyncio.sleep(0.2)
        assert r.pending_tasks == 0  # late completion collected

    asyncio.run(main())


def test_late_mismatch_halts_and_notifies_once(tmp_path: Path) -> None:
    async def main() -> None:
        notes = Notes()
        r = _runner(tmp_path, notes, deadline=0.05)

        async def slow_wrong() -> dict[str, Any]:
            try:
                await asyncio.sleep(0.15)
            except asyncio.CancelledError:
                await asyncio.sleep(0.15)
            return _response(lexora={"backend": "deep", "backend_type": "vllm"})

        out = await _run(r, slow_wrong)
        assert out.deadline_passed
        await asyncio.sleep(0.5)
        assert r.halt.latched and r.halt.flag_present()
        assert len(notes.sent) == 1 and RECOVERY_STEPS in notes.sent[0]
        assert r.pending_tasks == 0

    asyncio.run(main())


@pytest.mark.parametrize("late", [True, False])
def test_late_exception_or_match_does_not_halt(tmp_path: Path, late: bool) -> None:
    async def main() -> None:
        notes = Notes()
        r = _runner(tmp_path, notes, deadline=0.05)

        async def slow() -> dict[str, Any]:
            try:
                await asyncio.sleep(0.15)
            except asyncio.CancelledError:
                await asyncio.sleep(0.1)
            if late:
                raise RuntimeError("late failure")
            return _response()

        await _run(r, slow)
        await asyncio.sleep(0.4)
        assert not r.halt.latched and not notes.sent
        assert r.pending_tasks == 0

    asyncio.run(main())


def test_in_time_mismatch_latches_before_notification(tmp_path: Path) -> None:
    async def main() -> None:
        notes = Notes()
        r = _runner(tmp_path, notes)

        async def wrong() -> dict[str, Any]:
            return _response(lexora=None)

        out = await _run(r, wrong)
        assert out.mismatch and not out.usable
        assert r.halt.latched and r.halt.flag_present()
        assert notes.sent == []  # caller notifies after delivery
        r.schedule_notification(out)
        await asyncio.sleep(0.05)
        assert len(notes.sent) == 1

    asyncio.run(main())


def test_hanging_notification_is_bounded_and_collected(tmp_path: Path) -> None:
    async def main() -> None:
        r = _runner(tmp_path, Notes(hang=True))

        async def wrong() -> dict[str, Any]:
            return _response(lexora={"backend": "light", "backend_type": None})

        out = await _run(r, wrong)
        t0 = time.monotonic()
        r.schedule_notification(out)
        assert time.monotonic() - t0 < 0.05  # never delays the caller
        await asyncio.sleep(0.3)
        assert r.pending_tasks == 0

    asyncio.run(main())


def test_notification_does_not_count_toward_cap(tmp_path: Path) -> None:
    async def main() -> None:
        r = _runner(tmp_path, Notes(hang=True))

        async def wrong() -> dict[str, Any]:
            return _response(lexora=None)

        out = await _run(r, wrong)
        r.schedule_notification(out)
        await asyncio.sleep(0)
        assert r.pending_tasks == 1
        assert not r.inference_in_flight

    asyncio.run(main())


def test_cancelled_task_is_collected_without_loop_exception(tmp_path: Path) -> None:
    async def main() -> None:
        handled: list[dict[str, Any]] = []
        asyncio.get_running_loop().set_exception_handler(lambda _l, ctx: handled.append(ctx))
        r = _runner(tmp_path, Notes(), deadline=0.05)

        async def obedient() -> dict[str, Any]:
            await asyncio.sleep(3600)
            return _response()

        out = await _run(r, obedient)
        assert out.deadline_passed
        await asyncio.sleep(0.05)
        assert r.pending_tasks == 0
        assert handled == []

    asyncio.run(main())


def test_in_time_exception_is_an_error_outcome(tmp_path: Path) -> None:
    async def main() -> None:
        r = _runner(tmp_path, Notes())

        async def broken() -> dict[str, Any]:
            raise ValueError("bad")

        out = await _run(r, broken)
        assert out.error == "ValueError" and not out.usable
        await asyncio.sleep(0)
        assert r.pending_tasks == 0 and not r.halt.latched

    asyncio.run(main())


WRONG = {"backend": "deep", "backend_type": "vllm"}


def test_caller_cancel_pending_late_mismatch_notifies(tmp_path: Path) -> None:
    """#799 Obj-1-4: the caller is cancelled while inference is pending; the late mismatch still
    halts and notifies exactly once, through the done-callback, and the cancellation propagates."""

    async def main() -> None:
        notes = Notes()
        r = _runner(tmp_path, notes, deadline=5.0)

        async def slow_wrong() -> dict[str, Any]:
            await asyncio.sleep(0.1)
            return _response(lexora=WRONG)

        caller = asyncio.create_task(_run(r, slow_wrong))
        await asyncio.sleep(0.02)
        caller.cancel()
        with pytest.raises(asyncio.CancelledError):
            await caller
        await asyncio.sleep(0.4)
        assert r.halt.latched and r.halt.flag_present()
        assert len(notes.sent) == 1 and RECOVERY_STEPS in notes.sent[0]
        assert r.pending_tasks == 0

    asyncio.run(main())


def test_caller_cancel_after_done_mismatch_notifies(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """#799 Obj-1-4: inference finished (done-callback ran, slot open) and then the caller is
    cancelled before resuming; the caller's except path notifies exactly once."""

    async def main() -> None:
        notes = Notes()
        r = _runner(tmp_path, notes, deadline=5.0)
        loop = asyncio.get_running_loop()
        holder: dict[str, asyncio.Task[Any]] = {}

        async def fast_wrong() -> dict[str, Any]:
            # Queued ahead of the task's done-callbacks; cancels the caller one step after them.
            loop.call_soon(lambda: loop.call_soon(holder["caller"].cancel))
            return _response(lexora=WRONG)

        holder["caller"] = asyncio.create_task(_run(r, fast_wrong))
        with pytest.raises(asyncio.CancelledError):
            await holder["caller"]
        await asyncio.sleep(0.3)
        assert r.halt.latched
        assert len(notes.sent) == 1 and RECOVERY_STEPS in notes.sent[0]
        assert r.pending_tasks == 0

    with caplog.at_level("ERROR"):
        asyncio.run(main())
    assert any("caller_cancelled=1" in rec.getMessage() for rec in caplog.records)


def test_notification_waits_for_delivery_signal(tmp_path: Path) -> None:
    """#799 Obj-1-3: an in-time mismatch is not notified until the delivery signal is set, and
    a late mismatch waits the same way; an unset signal sends after the bound."""

    async def main() -> None:
        notes = Notes()
        r = _runner(tmp_path, notes, deadline=0.05)
        delivered = asyncio.Event()

        async def wrong() -> dict[str, Any]:
            return _response(lexora=WRONG)

        out = await r.run(wrong, tier="light", canonical_text=CANON, ask=ASK, delivered=delivered)
        r.schedule_notification(out, after=delivered)
        await asyncio.sleep(0.1)
        assert notes.sent == []
        delivered.set()
        await asyncio.sleep(0.05)
        assert len(notes.sent) == 1

        late_delivered = asyncio.Event()

        async def slow_wrong() -> dict[str, Any]:
            try:
                await asyncio.sleep(0.1)
            except asyncio.CancelledError:
                await asyncio.sleep(0.05)  # the deadline's cancel is only requested
            return _response(lexora=WRONG)

        out = await r.run(
            slow_wrong, tier="light", canonical_text=CANON, ask=ASK, delivered=late_delivered
        )
        assert out.deadline_passed
        await asyncio.sleep(0.2)
        assert len(notes.sent) == 1  # late mismatch found, still waiting for delivery
        late_delivered.set()
        await asyncio.sleep(0.05)
        assert len(notes.sent) == 2

    asyncio.run(main())


def test_aborted_delivery_sends_recovery_notice(tmp_path: Path) -> None:
    """#799 Obj-2-1: no timeout sends early; an aborted boundary sends the recovery notice."""

    async def main() -> None:
        notes = Notes()
        halt = EtiquetteHalt(tmp_path / "state" / "etiquette_halt.json")
        r = EtiquetteRunner(halt=halt, notify=notes, deadline_s=0.2, notify_timeout_s=0.1)

        async def wrong() -> dict[str, Any]:
            return _response(lexora=WRONG)

        out = await _run(r, wrong)
        sig = DeliverySignal()
        r.schedule_notification(out, after=sig)
        await asyncio.sleep(0.3)
        assert notes.sent == [] and r.pending_tasks == 1
        sig.abort()
        sig.delivered()  # a later delivered() does not undo the abort
        await asyncio.sleep(0.05)
        assert len(notes.sent) == 1 and notes.sent[0].startswith("The run ended before")
        assert sig.aborted and r.pending_tasks == 0

    asyncio.run(main())
