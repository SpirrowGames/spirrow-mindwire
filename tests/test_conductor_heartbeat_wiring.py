"""Heartbeat supervisors stopped at both ends of ``Conductor.run()`` (T48 increment C1).

Design v3 §2 (Bohr msg-15984), kept from v2 (msg-15812): at the end of a run the heartbeat is
stopped and awaited before anything is reported or released. A fake supervisor records when its
``stop()`` ran relative to the held-claim notice.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import pytest
from test_conductor_held_claim_kinds import _setup

from spirrow_mindwire.identity.claim_gate import HeartbeatOutcome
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
