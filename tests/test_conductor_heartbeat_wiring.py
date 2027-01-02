"""Heartbeat supervisors stopped at both ends of ``Conductor.run()`` (T48 increment C1).

Design v3 §2 (Bohr msg-15984), kept from v2 (msg-15812): at the end of a run the heartbeat is
stopped and awaited before anything is reported or released. A fake supervisor records when its
``stop()`` ran relative to the held-claim notice.
"""

from __future__ import annotations

import asyncio
import functools
import logging
from typing import Any

import pytest
from test_conductor_held_claim_kinds import _setup

from spirrow_mindwire.identity.claim_gate import HeartbeatOutcome, IdentityClaimLost
from spirrow_mindwire.value_objects import SessionHandle


class _FakeSupervisor:
    def __init__(self, order: list[str], outcome: HeartbeatOutcome | None = None) -> None:
        self.order = order
        self.outcome = outcome

    async def stop(self) -> HeartbeatOutcome | None:
        await asyncio.sleep(0)
        self.order.append("heartbeat_stopped")
        return self.outcome


async def _noop() -> None:
    return None


def _wire(end: str, outcome: HeartbeatOutcome | None = None) -> tuple[Any, list[str]]:
    conductor, handles = _setup()
    order: list[str] = []

    async def _notice() -> None:
        order.append("notice")

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        conductor._heartbeats["rid-1"] = _FakeSupervisor(order, outcome)  # type: ignore[assignment]
        if end == "raised":
            raise RuntimeError("A")
        return "outcome"

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    conductor._finalize_stop_row = _noop  # type: ignore[method-assign]
    conductor._notify_held_claims = _notice  # type: ignore[method-assign]
    return conductor, order


def test_run_end_stops_heartbeat_before_notice() -> None:
    conductor, order = _wire("normal")
    assert asyncio.run(conductor.run()) == "outcome"
    assert order == ["heartbeat_stopped", "notice"]
    assert conductor._heartbeats == {}


def test_raised_end_stops_heartbeat() -> None:
    conductor, order = _wire("raised")
    with pytest.raises(RuntimeError):
        asyncio.run(conductor.run())
    assert order == ["heartbeat_stopped", "notice"]
    assert conductor._heartbeats == {}


def test_lost_outcome_is_logged(caplog: pytest.LogCaptureFixture) -> None:
    conductor, _order = _wire("normal", HeartbeatOutcome.LOST)
    with caplog.at_level(logging.WARNING):
        asyncio.run(conductor.run())
    assert "identity_claim.heartbeat_lost" in caplog.text
    assert "request_id=rid-1" in caplog.text


class _EnabledGate:
    enabled = True


def _wire_running(order: list[str]) -> tuple[Any, asyncio.Event]:
    """A run whose rounds block until cancelled, with one heartbeat loop the test controls."""
    conductor, handles = _setup()
    conductor._identity_claim_gate = _EnabledGate()  # type: ignore[assignment]
    started = asyncio.Event()
    heartbeat: dict[str, asyncio.Future[HeartbeatOutcome]] = {}

    async def _notice() -> None:
        order.append("notice")

    async def _rounds(sessions: dict[str, SessionHandle]) -> Any:
        sessions.update(handles)
        fut: asyncio.Future[HeartbeatOutcome] = asyncio.get_running_loop().create_future()
        fut.add_done_callback(functools.partial(conductor._on_heartbeat_done, "rid-1"))
        heartbeat["rid-1"] = fut
        conductor._heartbeats["rid-1"] = _FakeSupervisor(order)  # type: ignore[assignment]
        started.set()
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            order.append("rounds_cancelled")
            raise
        return "outcome"

    conductor._run_rounds = _rounds  # type: ignore[method-assign]
    conductor._finalize_stop_row = _noop  # type: ignore[method-assign]
    conductor._notify_held_claims = _notice  # type: ignore[method-assign]
    conductor._test_heartbeat = heartbeat  # type: ignore[attr-defined]
    return conductor, started


def test_lost_mid_run_cancels_rounds() -> None:
    # Confirmed loss started the cancel: the rounds are cancelled, run() raises
    # IdentityClaimLost (an Exception), and the raised end stops the heartbeat before the notice.
    order: list[str] = []
    conductor, started = _wire_running(order)

    async def _main() -> None:
        run = asyncio.ensure_future(conductor.run())
        await started.wait()
        conductor._test_heartbeat["rid-1"].set_result(HeartbeatOutcome.LOST)
        with pytest.raises(IdentityClaimLost) as exc_info:
            await run
        assert exc_info.value.request_id == "rid-1"
        assert "rid-1" not in str(exc_info.value)

    asyncio.run(_main())
    assert order == ["rounds_cancelled", "heartbeat_stopped", "notice"]
    assert conductor._heartbeats == {}


def test_outside_cancel_stays_cancel_and_stops_heartbeat() -> None:
    # An outside cancel of run() is re-raised as CancelledError, not as a claim loss, and the
    # heartbeat is still stopped and awaited; a cancel sends no notice (A2b-2b-2).
    order: list[str] = []
    conductor, started = _wire_running(order)

    async def _main() -> None:
        run = asyncio.ensure_future(conductor.run())
        await started.wait()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    asyncio.run(_main())
    assert order == ["rounds_cancelled", "heartbeat_stopped"]
    assert conductor._heartbeats == {}


def test_alive_or_not_held_outcome_does_not_cancel() -> None:
    order: list[str] = []
    conductor, started = _wire_running(order)

    async def _main() -> None:
        run = asyncio.ensure_future(conductor.run())
        await started.wait()
        conductor._test_heartbeat["rid-1"].set_result(HeartbeatOutcome.NOT_HELD)
        await asyncio.sleep(0.01)
        assert not run.done()
        run.cancel()
        with pytest.raises(asyncio.CancelledError):
            await run

    asyncio.run(_main())
    assert conductor._claim_lost is None
