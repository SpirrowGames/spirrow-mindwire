"""C1 quota telemetry (T-quota-aware-backend-swap-claude-codex W3, PR B).

Pins the claims in :mod:`spirrow_mindwire.adapters._quota_telemetry`: INV-0, the exact key
set of a line, the kept windows, ``observed_at=null`` / ``attribution=unconfirmed``, the unit
gate, the preliminary metrics, and that a failing or blocking log path never fails or holds
a turn past its budget.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    RateLimitEvent,
    RateLimitInfo,
    ResultMessage,
    TextBlock,
)

from spirrow_mindwire.adapters import _quota_telemetry as qt
from spirrow_mindwire.adapters._quota_telemetry import (
    ENV_HOST,
    QUOTA_LOG_KEYS,
    QuotaTelemetry,
    quota_telemetry_from_env,
    reduce_rate_limit_info,
)
from spirrow_mindwire.adapters.claude_code_sdk import ClaudeCodeSdkAdapter, _drain_reply
from spirrow_mindwire.adapters.implementer import ImplementerSdkAdapter
from spirrow_mindwire.obligations import load_manifest
from spirrow_mindwire.ports import SpawnContext
from spirrow_mindwire.thread_context import build_thread_context
from spirrow_mindwire.value_objects import (
    ChatroomEvent,
    Event,
    EventType,
    NewMessagePayload,
    ReplyDraft,
    Role,
    ThreadRef,
)

_LOGGER = "spirrow_mindwire.adapters._quota_telemetry"
_SINK = "spirrow_mindwire.adapters._quota_telemetry.sink"


@pytest.fixture(autouse=True)
def _capture_the_quota_sink(caplog: pytest.LogCaptureFixture) -> Iterator[None]:
    """The sink does not propagate (Obj-1-1), so attach caplog to it directly."""
    sink = logging.getLogger(_SINK)
    sink.addHandler(caplog.handler)
    try:
        yield
    finally:
        sink.removeHandler(caplog.handler)


_T0 = datetime(2026, 12, 18, 3, 0, tzinfo=UTC)
_RESETS = int(datetime(2026, 12, 18, 8, 0, tzinfo=UTC).timestamp())
_RAW_SECRET = "RAW-SECRET-FIELD"


def _rle(
    window: str | None,
    utilization: Any = 0.42,
    resets_at: Any = _RESETS,
) -> RateLimitEvent:
    return RateLimitEvent(
        rate_limit_info=RateLimitInfo(
            status="allowed_warning",
            resets_at=resets_at,
            rate_limit_type=window,  # type: ignore[arg-type]
            utilization=utilization,
            overage_disabled_reason=_RAW_SECRET,
            raw={"secret": _RAW_SECRET},
        ),
        uuid="evt-uuid-secret",
        session_id="cc-session-secret",
    )


def _clock(*times: datetime) -> Any:
    it: Iterator[datetime] = iter(times)
    return lambda: next(it)


def _fields(line: str, prefix: str) -> dict[str, str]:
    assert line.startswith(prefix), line
    return dict(tok.split("=", 1) for tok in line[len(prefix) :].split())


def _lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name in (_LOGGER, _SINK)]


# --------------------------------------------------------------------------- #
# INV-0 and configuration
# --------------------------------------------------------------------------- #


def test_inv0_unset_env_collects_and_logs_nothing(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        assert quota_telemetry_from_env({}) is None
        assert quota_telemetry_from_env({ENV_HOST: ""}) is None
    assert _lines(caplog) == []


@pytest.mark.parametrize(
    "bad", ["Host-A", "100.64.0.1", "a.b", "x" * 64, "-lead", "a b", "loop-1\n"]
)
def test_a_non_logical_host_disables_c1_without_echoing_it(
    bad: str, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        assert quota_telemetry_from_env({ENV_HOST: bad}) is None
    [line] = _lines(caplog)
    assert bad not in line


def test_a_logical_host_enables_c1_with_the_unit_gate_from_the_sdk_version() -> None:
    on = quota_telemetry_from_env({ENV_HOST: "loop-1"}, sdk_version=lambda: "0.1.77")
    assert on is not None and on.host == "loop-1" and on.unit_confirmed
    other = quota_telemetry_from_env({ENV_HOST: "loop-1"}, sdk_version=lambda: "0.2.0")
    assert other is not None and not other.unit_confirmed
    unknown = quota_telemetry_from_env({ENV_HOST: "loop-1"}, sdk_version=lambda: None)
    assert unknown is not None and not unknown.unit_confirmed


def test_a_cli_path_override_leaves_the_unit_unconfirmed() -> None:
    q = quota_telemetry_from_env(
        {ENV_HOST: "loop-1"}, sdk_version=lambda: "0.1.77", cli_path="/opt/claude"
    )
    assert q is not None and q.unit_confirmed is False


def test_the_installed_sdk_is_a_confirmed_version() -> None:
    # If this fails after an SDK bump, re-read the bundled CLI's utilization handling before
    # adding the new version to UTILIZATION_UNIT_CONFIRMED_SDK_VERSIONS.
    assert qt._installed_sdk_version() in qt.UTILIZATION_UNIT_CONFIRMED_SDK_VERSIONS


# --------------------------------------------------------------------------- #
# Reduction: windows, unit, reason codes
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize(
    "window", ["seven_day_opus", "seven_day_sonnet", "overage", None, "future_window"]
)
def test_only_five_hour_and_seven_day_are_kept(window: str | None) -> None:
    assert reduce_rate_limit_info(_rle(window).rate_limit_info, unit_confirmed=True) is None


def test_a_fraction_becomes_a_percentage_when_the_unit_is_confirmed() -> None:
    reduced = reduce_rate_limit_info(_rle("five_hour", 0.42).rate_limit_info, unit_confirmed=True)
    assert reduced is not None
    window, pct, resets_at, code = reduced
    assert (window, code) == ("five_hour", "ok")
    assert pct == pytest.approx(42.0)
    assert resets_at == datetime(2026, 12, 18, 8, 0, tzinfo=UTC)


def test_unconfirmed_sdk_version_is_schema_mismatch() -> None:
    reduced = reduce_rate_limit_info(_rle("seven_day", 0.5).rate_limit_info, unit_confirmed=False)
    assert reduced is not None
    assert reduced[1] is None and reduced[3] == "schema_mismatch"


@pytest.mark.parametrize("value", [1.5, -0.1, 42, "0.4", True])
def test_out_of_range_or_non_numeric_utilization_is_schema_mismatch(value: Any) -> None:
    reduced = reduce_rate_limit_info(_rle("five_hour", value).rate_limit_info, unit_confirmed=True)
    assert reduced is not None
    assert reduced[1] is None and reduced[3] == "schema_mismatch"


def test_missing_fields_are_no_field() -> None:
    no_util = reduce_rate_limit_info(_rle("five_hour", None).rate_limit_info, unit_confirmed=True)
    no_reset = reduce_rate_limit_info(
        _rle("five_hour", 0.1, None).rate_limit_info, unit_confirmed=True
    )
    assert no_util is not None and no_util[3] == "no_field" and no_util[1] is None
    assert no_reset is not None and no_reset[3] == "no_field" and no_reset[2] is None
    assert no_reset[1] == pytest.approx(10.0)


def test_a_non_numeric_reset_is_schema_mismatch() -> None:
    reduced = reduce_rate_limit_info(
        _rle("five_hour", 0.1, "soon").rate_limit_info, unit_confirmed=True
    )
    assert reduced is not None and reduced[3] == "schema_mismatch" and reduced[1] is None


# --------------------------------------------------------------------------- #
# The lines
# --------------------------------------------------------------------------- #


@pytest.mark.anyio
async def test_event_line_carries_exactly_the_pinned_keys(
    caplog: pytest.LogCaptureFixture,
) -> None:
    q = QuotaTelemetry(host="loop-1", unit_confirmed=True, now=_clock(_T0))
    q.on_rate_limit(_rle("five_hour", 0.42))
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await q.flush_after_turn()
    event_line, turn_line = _lines(caplog)
    fields = _fields(event_line, "quota-telemetry event ")
    # Spelled out here, not imported: widening the disclosed schema must be a test edit.
    assert set(fields) == {
        "source",
        "window",
        "used_percent",
        "resets_at",
        "observed_at",
        "received_at",
        "host",
        "result_code",
        "attribution",
        "received_count",
        "interval_s",
    }
    assert set(fields) == QUOTA_LOG_KEYS
    assert fields["source"] == "sdk_event"
    assert fields["window"] == "five_hour"
    assert float(fields["used_percent"]) == pytest.approx(42.0)
    assert fields["observed_at"] == "None"
    assert fields["received_at"] == _T0.isoformat()
    assert fields["resets_at"] == "2026-12-18T08:00:00+00:00"
    assert fields["host"] == "loop-1"
    assert fields["result_code"] == "ok"
    assert fields["attribution"] == "unconfirmed"
    assert fields["received_count"] == "1"
    assert fields["interval_s"] == "None"
    for line in (event_line, turn_line):
        assert _RAW_SECRET not in line
        assert "secret" not in line
    assert _fields(turn_line, "quota-telemetry turn ") == {
        "host": "loop-1",
        "source": "sdk_event",
        "rate_limit_events": "1",
        "kept": "1",
        "dropped": "0",
    }


@pytest.mark.anyio
async def test_count_and_interval_are_per_window_and_survive_turns(
    caplog: pytest.LogCaptureFixture,
) -> None:
    q = QuotaTelemetry(
        host="loop-1",
        unit_confirmed=True,
        now=_clock(_T0, _T0 + timedelta(seconds=5), _T0 + timedelta(seconds=90)),
    )
    q.on_rate_limit(_rle("five_hour"))
    q.on_rate_limit(_rle("seven_day"))
    q.on_rate_limit(_rle("overage"))
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await q.flush_after_turn()
        q.on_rate_limit(_rle("five_hour"))
        await q.flush_after_turn()
    lines = _lines(caplog)
    first_turn = _fields(lines[2], "quota-telemetry turn ")
    assert (first_turn["rate_limit_events"], first_turn["kept"], first_turn["dropped"]) == (
        "3",
        "2",
        "1",
    )
    second = _fields(lines[3], "quota-telemetry event ")
    assert second["window"] == "five_hour"
    assert second["received_count"] == "2"
    assert float(second["interval_s"]) == pytest.approx(90.0)
    assert _fields(lines[4], "quota-telemetry turn ")["rate_limit_events"] == "1"


@pytest.mark.anyio
async def test_a_turn_with_no_event_still_writes_the_summary(
    caplog: pytest.LogCaptureFixture,
) -> None:
    q = QuotaTelemetry(host="loop-1", unit_confirmed=True)
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await q.flush_after_turn()
    [line] = _lines(caplog)
    assert _fields(line, "quota-telemetry turn ")["rate_limit_events"] == "0"


# --------------------------------------------------------------------------- #
# Fault injection
# --------------------------------------------------------------------------- #


def test_on_rate_limit_swallows_a_malformed_event() -> None:
    q = QuotaTelemetry(host="loop-1", unit_confirmed=True)

    def boom() -> datetime:
        raise RuntimeError("clock broke")

    q.now = boom
    q.on_rate_limit(_rle("five_hour"))  # raises inside, must not escape
    q.on_rate_limit(object())  # not an event at all


@pytest.mark.parametrize("value", [10**400, -(10**400)])
def test_a_huge_integer_utilization_is_schema_mismatch(value: int) -> None:
    reduced = reduce_rate_limit_info(_rle("five_hour", value).rate_limit_info, unit_confirmed=True)
    assert reduced is not None
    assert reduced[1] is None and reduced[3] == "schema_mismatch"


@pytest.mark.anyio
@pytest.mark.parametrize("window", [[], {}, "five_hour"])
async def test_every_event_is_kept_or_dropped_in_the_summary(
    window: Any, caplog: pytest.LogCaptureFixture
) -> None:
    q = QuotaTelemetry(host="loop-1", unit_confirmed=True, now=_clock(_T0))
    util: Any = 10**400 if window == "five_hour" else 0.4
    q.on_rate_limit(_rle(window, util))
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await q.flush_after_turn()
    turn_line = _lines(caplog)[-1]
    fields = _fields(turn_line, "quota-telemetry turn ")
    events, kept, dropped = (
        int(fields["rate_limit_events"]),
        int(fields["kept"]),
        int(fields["dropped"]),
    )
    assert events == 1 and kept + dropped == events


def test_an_invalid_host_with_a_raising_warning_handler_is_still_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import spirrow_mindwire.adapters._quota_telemetry as mod

    def boom(*_a: object, **_k: object) -> None:
        raise OSError("log disk gone")

    monkeypatch.setattr(mod.logger, "warning", boom)
    assert quota_telemetry_from_env({ENV_HOST: "Bad-Host"}) is None


class _BlockingHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__()
        self.gate = threading.Event()

    def emit(self, record: logging.LogRecord) -> None:
        self.gate.wait(timeout=10)


@pytest.mark.anyio
async def test_flush_swallows_a_raising_handler(monkeypatch: pytest.MonkeyPatch) -> None:
    q = QuotaTelemetry(host="loop-1", unit_confirmed=True)
    q.on_rate_limit(_rle("five_hour"))

    def raising_info(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(qt.sink_logger, "info", raising_info)
    await q.flush_after_turn()


class _BlockedSink:
    """Put a blocking handler on the quota sink; release it on exit."""

    def __enter__(self) -> _BlockingHandler:
        self.handler = _BlockingHandler()
        logging.getLogger(_SINK).addHandler(self.handler)
        return self.handler

    def __exit__(self, *_a: object) -> None:
        self.handler.gate.set()
        logging.getLogger(_SINK).removeHandler(self.handler)


@pytest.mark.anyio
async def test_flush_returns_within_budget_when_handler_blocks() -> None:
    with _BlockedSink():
        q = QuotaTelemetry(host="loop-1", unit_confirmed=True)
        q.on_rate_limit(_rle("five_hour"))
        started = time.monotonic()
        await q.flush_after_turn(budget_s=0.2)
        assert time.monotonic() - started < 1.5


@pytest.mark.anyio
async def test_repeated_timeouts_keep_the_queue_bounded() -> None:
    with _BlockedSink():
        q = QuotaTelemetry(host="loop-1", unit_confirmed=True)
        started = time.monotonic()
        for _ in range(qt.MAX_QUEUED_BATCHES * 3):
            q.on_rate_limit(_rle("five_hour"))
            await q.flush_after_turn(budget_s=0.05)
        assert qt._queue.qsize() <= qt.MAX_QUEUED_BATCHES
        assert len([t for t in threading.enumerate() if t.name == "quota-telemetry"]) == 1
        assert time.monotonic() - started < 0.05 * qt.MAX_QUEUED_BATCHES * 3 + 2.0


@pytest.mark.anyio
async def test_ordinary_logging_is_not_blocked_by_a_blocked_quota_sink(
    caplog: pytest.LogCaptureFixture,
) -> None:
    with _BlockedSink(), caplog.at_level(logging.INFO):
        q = QuotaTelemetry(host="loop-1", unit_confirmed=True)
        q.on_rate_limit(_rle("five_hour"))
        await q.flush_after_turn(budget_s=0.1)
        assert not logging.getLogger(_SINK).propagate
        started = time.monotonic()
        logging.getLogger("spirrow_mindwire.conductor.core").info("ordinary line")
        logging.getLogger(_LOGGER).info("module line")
        assert time.monotonic() - started < 0.5
        assert "ordinary line" in caplog.text


@pytest.mark.anyio
async def test_a_slow_formatter_stays_inside_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    real = qt.QuotaObservation.log_fields

    def slow(self: Any, host: str) -> Any:
        time.sleep(0.5)
        return real(self, host)

    monkeypatch.setattr(qt.QuotaObservation, "log_fields", slow)
    q = QuotaTelemetry(host="loop-1", unit_confirmed=True)
    for _ in range(5):
        q.on_rate_limit(_rle("five_hour"))
    started = time.monotonic()
    await q.flush_after_turn(budget_s=0.2)
    assert time.monotonic() - started < 0.45


def test_the_default_budget_is_two_seconds() -> None:
    assert qt.POST_TURN_BUDGET_S == 2.0


# --------------------------------------------------------------------------- #
# The drain and both Claude adapters
# --------------------------------------------------------------------------- #


def _result() -> ResultMessage:
    return ResultMessage(
        subtype="success",
        duration_ms=1,
        duration_api_ms=1,
        is_error=False,
        num_turns=1,
        session_id="s",
        stop_reason="end_turn",
        result="ok",
    )


class _Client:
    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail

    async def connect(self) -> None:
        return None

    async def query(self, prompt: str) -> None:
        return None

    async def receive_response(self) -> AsyncIterator[Any]:
        yield _rle("five_hour", 0.3)
        yield AssistantMessage(content=[TextBlock(text="ok")], model="m")
        yield _rle("seven_day_opus", 0.9)
        if self.fail:
            raise RuntimeError("stream broke")
        yield _result()

    async def interrupt(self) -> None:
        return None

    async def disconnect(self) -> None:
        return None


@pytest.mark.anyio
async def test_the_drain_without_a_callback_ignores_rate_limit_events() -> None:
    assert await _drain_reply(_Client()) == "ok"


@pytest.mark.anyio
async def test_the_drain_hands_every_rate_limit_event_to_the_callback() -> None:
    seen: list[Any] = []
    assert await _drain_reply(_Client(), on_rate_limit=seen.append) == "ok"
    assert [e.rate_limit_info.rate_limit_type for e in seen] == ["five_hour", "seven_day_opus"]
    seen.clear()
    assert await _drain_reply(_Client(), turn_timeout_seconds=30, on_rate_limit=seen.append) == "ok"
    assert len(seen) == 2


def _thread_ref() -> ThreadRef:
    return ThreadRef(project_id="p", thread_id="T-x", chatroom_uri="mc://t/1")


def _event() -> ChatroomEvent:
    msgs = [{"msg_id": "msg-1", "author": "a", "content": "hi"}]
    return ChatroomEvent(
        event_id="T-x:msg-1",
        event_type=EventType.NEW_MESSAGE,
        thread_ref=_thread_ref(),
        occurred_at=_T0,
        payload=NewMessagePayload(msg_id="msg-1", author="human", body="go", parent_msg_id=None),
        thread_context=build_thread_context(msgs, trigger_msg_id="msg-1"),
    )


def _ctx(role: Role, instance: str) -> SpawnContext:
    async def on_reply(_d: ReplyDraft) -> None:
        return None

    async def on_event_log(_e: Event) -> None:
        return None

    return SpawnContext(
        on_reply=on_reply, on_event_log=on_event_log, own_role=role, own_instance_id=instance
    )


class _NoJobModule:
    def create_job(self, _session_id: str) -> Any:
        raise NotImplementedError("no Job Object in this test")


async def _proposer(tmp_path: Path, client: _Client) -> tuple[Any, Any]:
    adapter = ClaudeCodeSdkAdapter(cwd=tmp_path, client_factory=lambda _o: client)
    handle = await adapter.spawn(_thread_ref(), Role.PROPOSER, _ctx(Role.PROPOSER, "proposer-1"))
    return adapter, handle


async def _implementer(tmp_path: Path, client: _Client) -> tuple[Any, Any]:
    adapter = ImplementerSdkAdapter(
        cwd=tmp_path,
        obligations=load_manifest(),
        inference_base_url="https://api.anthropic.com",
        client_factory=lambda _o: client,
        job_module=_NoJobModule(),
    )
    handle = await adapter.spawn(
        _thread_ref(), Role.IMPLEMENTER, _ctx(Role.IMPLEMENTER, "implementer-1")
    )
    return adapter, handle


@pytest.mark.anyio
@pytest.mark.parametrize("make", [_proposer, _implementer])
async def test_inv0_adapters_write_no_quota_line_when_unset(
    make: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.delenv(ENV_HOST, raising=False)
    adapter, handle = await make(tmp_path, _Client())
    assert adapter._sessions[handle].quota is None
    with caplog.at_level(logging.DEBUG, logger=_LOGGER):
        await adapter.deliver_event(handle, _event())
    assert _lines(caplog) == []


@pytest.mark.anyio
@pytest.mark.parametrize("make", [_proposer, _implementer])
async def test_adapters_write_the_turns_quota_lines_when_set(
    make: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(ENV_HOST, "loop-1")
    adapter, handle = await make(tmp_path, _Client())
    with caplog.at_level(logging.INFO, logger=_LOGGER):
        await adapter.deliver_event(handle, _event())
    event_line, turn_line = _lines(caplog)
    assert _fields(event_line, "quota-telemetry event ")["window"] == "five_hour"
    assert _fields(turn_line, "quota-telemetry turn ")["dropped"] == "1"


@pytest.mark.anyio
@pytest.mark.parametrize("make", [_proposer, _implementer])
async def test_a_failed_turn_still_flushes_what_arrived_and_fails_for_its_own_reason(
    make: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(ENV_HOST, "loop-1")
    adapter, handle = await make(tmp_path, _Client(fail=True))
    with caplog.at_level(logging.INFO, logger=_LOGGER), pytest.raises(Exception, match="stream"):
        await adapter.deliver_event(handle, _event())
    assert len(_lines(caplog)) == 2


@pytest.mark.anyio
@pytest.mark.parametrize("make", [_proposer, _implementer])
async def test_a_broken_quota_log_does_not_fail_the_turn(
    make: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(ENV_HOST, "loop-1")

    def raising_info(*_a: Any, **_k: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(qt.sink_logger, "info", raising_info)
    adapter, handle = await make(tmp_path, _Client())
    await adapter.deliver_event(handle, _event())
    assert adapter._sessions[handle].state.value == "idle"
