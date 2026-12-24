"""C1: Claude subscription rate-limit observations, written to local telemetry only.

T-quota-aware-backend-swap-claude-codex, stage 1, W3 (PR B). Design: Bohr msg-12345 §2,
msg-12347 Obj-5-3 / Obj-5-4, msg-12512 §2, msg-12516 Obj-8-1 (Einstein msg-12517 / msg-12671).

**What this records.** The Claude Agent SDK surfaces the CLI's ``rate_limit_event`` as a
:class:`claude_agent_sdk.RateLimitEvent`. The adapter hands every such event to
:meth:`QuotaTelemetry.on_rate_limit` while it drains a turn, and after the turn calls
:meth:`QuotaTelemetry.flush_after_turn`, which writes one log line per kept event and one
per-turn summary line. Nothing is sent to Magickit: the external write path is only built
once check 5 of the thread's open-checks list holds (msg-12512 §2).

**Reader and surface.** The reader is the operator during the stage-1 preliminary study. The
``quota-telemetry`` lines are appended to the file named by ``MINDWIRE_QUOTA_TELEMETRY_LOG``
(a local file on the machine running the turn, not the conductor log); the operator reads
that file, and checks that collection works by seeing a ``quota-telemetry turn`` line appear
after each turn. This module never posts to a chatroom thread.

**Field rules (the Tier A boundary).** A line carries numbers, UTC times, a logical host
name and enum codes only: no exception text, no raw event, no ``raw`` dict, no session or
account identifier. The exact key set is :data:`QUOTA_LOG_KEYS`, pinned by
``tests/test_quota_telemetry.py::test_event_line_carries_exactly_the_pinned_keys``.

- ``window``: only ``five_hour`` and ``seven_day`` are kept; ``seven_day_opus``,
  ``seven_day_sonnet``, ``overage`` and unknown types are dropped (msg-12345 §2), counted
  only in the summary's ``dropped`` count.
- ``observed_at`` is always ``null``: the event carries no time of its own (msg-12347
  Obj-5-3). The time this process received it is ``received_at``. C1 therefore adds nothing
  to the formal stage-1 aggregation, however many events arrive.
- ``attribution`` is always ``unconfirmed`` and there is no ``quota_target``: no role's C1
  is bound to an account (msg-12516 Obj-8-1). ``host`` tells machines apart only.
- ``used_percent``: see :data:`UTILIZATION_UNIT_CONFIRMED_SDK_VERSIONS`.
- ``received_count`` / ``interval_s``: the preliminary metrics (does a value arrive, how many,
  how far apart), per window, over this session.

**INV-0.** With ``MINDWIRE_QUOTA_TELEMETRY_HOST`` unset, :func:`quota_telemetry_from_env`
returns ``None``, the adapter passes no rate-limit callback to the drain, and nothing here
runs — pinned by ``tests/test_quota_telemetry.py::test_inv0_unset_env_collects_and_logs_nothing``.

**Never fails a turn.** :meth:`QuotaTelemetry.on_rate_limit` and
:meth:`QuotaTelemetry.flush_after_turn` swallow every exception, and the flush returns within
its budget (2 s by default) even when the log handler blocks — pinned by
``tests/test_quota_telemetry.py::test_flush_returns_within_budget_when_handler_blocks`` and
``tests/test_quota_telemetry.py::test_flush_swallows_a_raising_handler``.

**Isolated sink.** Quota lines go to :data:`sink_logger`, which does not propagate to the
conductor's handlers. Its one handler writes with ``os.write`` to a file descriptor this
module opens on ``MINDWIRE_QUOTA_TELEMETRY_LOG`` and owns alone: it shares no handler, no
Python stream and no stream lock with ordinary logging, so a blocked quota write cannot block
ordinary logging — pinned by
``tests/test_quota_telemetry.py::test_ordinary_logging_is_not_blocked_by_a_blocked_quota_sink``.
With the host set but no usable destination, C1 is off (no isolated destination, no output)
— pinned by ``tests/test_quota_telemetry.py::test_no_isolated_destination_turns_c1_off``.
One module-level writer thread drains a bounded queue (:data:`MAX_QUEUED_BATCHES`); a batch
that does not fit is dropped, and a batch (or the rest of one) whose deadline has passed is
discarded — pinned by
``tests/test_quota_telemetry.py::test_expired_output_is_discarded_and_a_fresh_batch_arrives``.
The deadline starts when the flush is called and covers formatting, which runs on the writer
thread one observation at a time, with the deadline checked before formatting each line and
again before writing it — pinned by
``tests/test_quota_telemetry.py::test_a_slow_formatter_stays_inside_the_budget`` and
``tests/test_quota_telemetry.py::test_an_expired_slow_batch_frees_the_writer_for_the_next``.
A write or a formatting step already started when its deadline passes is not interrupted:
that one line may still be written late, and the writer thread waits on it.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import queue
import re
import stat
import threading
import time
from collections.abc import Callable, Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from importlib import metadata
from typing import Any

logger = logging.getLogger(__name__)

sink_logger = logging.getLogger(f"{__name__}.sink")
"""Where quota lines go. Does not propagate, so no conductor handler ever runs a quota write."""

MAX_QUEUED_BATCHES = 4
"""Upper bound on flushes waiting for the writer thread; one more is dropped, not queued."""


def _fd_write(fd: int, data: bytes) -> None:
    """The one place a quota byte is written (a seam for the blocked-write tests)."""
    while data:
        n = os.write(fd, data)
        data = data[n:]


class _SinkHandler(logging.Handler):
    """Writes to the module-owned descriptor :data:`_sink_fd` (nothing when it is unset).
    Only the writer thread calls it, so ``handle`` skips the handler lock and ``flush`` is a
    no-op: ``logging.shutdown`` never waits on a blocked quota write."""

    def handle(self, record: logging.LogRecord) -> bool:
        if not self.filter(record):
            return False
        self.emit(record)
        return True

    def emit(self, record: logging.LogRecord) -> None:
        fd = _sink_fd
        if fd is None:
            return
        with contextlib.suppress(Exception):
            _fd_write(fd, (self.format(record) + "\n").encode("utf-8"))

    def flush(self) -> None:
        return


if not any(isinstance(h, _SinkHandler) for h in sink_logger.handlers):
    sink_logger.addHandler(_SinkHandler())
sink_logger.setLevel(logging.INFO)
sink_logger.propagate = False

_sink_fd: int | None = None
_sink_path: str | None = None
_sink_lock = threading.Lock()


def _open_sink(path: str) -> bool:
    """Open the descriptor quota lines are appended to. Never raises, never blocks on a
    special file.

    The destination is fixed for the process: the first path that opens successfully is
    kept, a later call with the same path reuses it, and a call with a different path is
    refused (``False``, so that collector stays off) — so a collector never writes to a file
    other than the one it was configured with, and the descriptor is never closed or
    replaced while the writer may hold it (Obj-3-2). Pinned by
    ``tests/test_quota_telemetry.py::test_a_second_destination_is_refused_and_the_first_kept``.

    The open uses ``O_NONBLOCK`` where the platform has it, and the opened descriptor must be
    a regular file; anything else (a FIFO, a character device, a directory) is closed and
    refused (Obj-3-1). Pinned by
    ``tests/test_quota_telemetry.py::test_a_readerless_fifo_is_refused_without_blocking``,
    ``tests/test_quota_telemetry.py::test_a_special_file_destination_is_refused`` and
    ``tests/test_quota_telemetry.py::test_no_isolated_destination_turns_c1_off``.
    """
    global _sink_fd, _sink_path
    try:
        with _sink_lock:
            if _sink_fd is not None:
                return _sink_path == path
            flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NONBLOCK", 0)
            fd = os.open(path, flags, 0o600)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise OSError("quota-telemetry destination is not a regular file")
            except Exception:
                os.close(fd)
                raise
            _sink_fd, _sink_path = fd, path
        return True
    except Exception:
        return False


_Batch = tuple[float, "Callable[[], Iterable[Callable[[], str]]]", "Callable[[], None]"]
_queue: queue.Queue[_Batch] = queue.Queue(maxsize=MAX_QUEUED_BATCHES)
_writer_lock = threading.Lock()
_writer: threading.Thread | None = None


def _writer_loop() -> None:
    while True:
        deadline, build, settle = _queue.get()
        try:
            if time.monotonic() < deadline:
                for make_line in build():
                    if time.monotonic() >= deadline:
                        break  # past the deadline: do not start formatting the rest
                    line = make_line()
                    if time.monotonic() >= deadline:
                        break  # formatted too late: discard it and the rest
                    sink_logger.info("%s", line)
        except Exception:
            pass
        finally:
            with contextlib.suppress(Exception):
                settle()


def _submit(batch: _Batch) -> bool:
    global _writer
    with _writer_lock:
        if _writer is None or not _writer.is_alive():
            _writer = threading.Thread(target=_writer_loop, name="quota-telemetry", daemon=True)
            _writer.start()
    try:
        _queue.put_nowait(batch)
    except queue.Full:
        return False
    return True


ENV_HOST = "MINDWIRE_QUOTA_TELEMETRY_HOST"
"""Logical name of the machine running the turn. Unset = C1 off (INV-0)."""

ENV_LOG = "MINDWIRE_QUOTA_TELEMETRY_LOG"
"""Local file the quota lines are appended to. Unset or unopenable = C1 off."""

POST_TURN_BUDGET_S = 2.0
"""Upper bound on the post-turn write (msg-12345 §2: 待ち時間の上限は 2 秒)."""

SOURCE = "sdk_event"

QUOTA_WINDOWS: frozenset[str] = frozenset({"five_hour", "seven_day"})

RESULT_OK = "ok"
RESULT_NO_FIELD = "no_field"
RESULT_SCHEMA_MISMATCH = "schema_mismatch"
RESULT_CODES: frozenset[str] = frozenset({RESULT_OK, RESULT_NO_FIELD, RESULT_SCHEMA_MISMATCH})
"""The reason codes C1 can emit (``schema_mismatch``: msg-12347 Obj-5-4)."""

ATTRIBUTION_UNCONFIRMED = "unconfirmed"

UTILIZATION_UNIT_CONFIRMED_SDK_VERSIONS: frozenset[str] = frozenset({"0.1.77"})
"""SDK versions whose bundled CLI was read to confirm ``utilization`` is a 0-1 fraction.

Read at ``origin/develop`` f0a0028f on 2026-12-18, in the ``claude.exe`` bundled with
``claude_agent_sdk`` 0.1.77: the CLI sets ``utilization`` to
``Number(anthropic-ratelimit-unified-<5h|7d>-utilization)``, compares it against warning
thresholds ``0.9`` / ``0.75`` / ``0.5`` / ``0.25``, and builds the statusLine's
``rate_limits.<window>.used_percentage`` as ``utilization*100``. The SDK passes the value
through unchanged (``info.get("utilization")``). That reading is history, not a test.

Under any other installed SDK version the unit is unconfirmed again, so ``used_percent`` is
``null`` with ``result_code=schema_mismatch`` (msg-12347 Obj-5-4) — pinned by
``tests/test_quota_telemetry.py::test_unconfirmed_sdk_version_is_schema_mismatch``."""

QUOTA_LOG_KEYS: frozenset[str] = frozenset(
    {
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
)
"""The exact key set of one event line."""

_HOST_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def _installed_sdk_version() -> str | None:
    try:
        return metadata.version("claude-agent-sdk")
    except Exception:
        return None


def quota_telemetry_from_env(
    environ: Mapping[str, str] | None = None,
    *,
    sdk_version: Callable[[], str | None] = _installed_sdk_version,
    cli_path: object | None = None,
) -> QuotaTelemetry | None:
    """Build the per-session collector, or ``None`` when C1 is off.

    Off when ``MINDWIRE_QUOTA_TELEMETRY_HOST`` is unset or empty (INV-0), and also when it is
    not a logical name (lowercase letters, digits and ``-``, at most 63 characters): a value
    that does not look like a logical name may be a hostname or an address, which must not
    reach a log line, so it is refused with a warning that does not echo it. Off as well when
    ``MINDWIRE_QUOTA_TELEMETRY_LOG`` is unset, is not a regular file that opens for append
    without blocking, or differs from the destination this process already uses (see
    :func:`_open_sink`).

    The unit evidence is for the CLI bundled with the confirmed SDK version, so an adapter
    that overrides the executable (``cli_path`` set) gets ``unit_confirmed=False`` and its
    values are ``schema_mismatch`` — pinned by
    ``tests/test_quota_telemetry.py::test_a_cli_path_override_leaves_the_unit_unconfirmed``.
    """
    env = os.environ if environ is None else environ
    host = env.get(ENV_HOST, "")
    if not host:
        return None
    if not _HOST_RE.fullmatch(host):
        # Best-effort diagnostic: a raising handler must not turn "C1 off" into a failed
        # spawn. Pinned by tests/test_quota_telemetry.py::
        # test_an_invalid_host_with_a_raising_warning_handler_is_still_off.
        with contextlib.suppress(Exception):
            logger.warning(
                "quota-telemetry disabled: %s is not a logical name (value not logged)", ENV_HOST
            )
        return None
    log_path = env.get(ENV_LOG, "")
    if not log_path or not _open_sink(log_path):
        # No isolated destination: C1 stays off rather than write where ordinary logging
        # writes. Pinned by tests/test_quota_telemetry.py::
        # test_no_isolated_destination_turns_c1_off.
        with contextlib.suppress(Exception):
            logger.warning("quota-telemetry disabled: %s is unset or cannot be opened", ENV_LOG)
        return None
    version = sdk_version()
    return QuotaTelemetry(
        host=host,
        unit_confirmed=cli_path is None
        and version is not None
        and version in UTILIZATION_UNIT_CONFIRMED_SDK_VERSIONS,
    )


def _iso(dt: datetime | None) -> str | None:
    return None if dt is None else dt.astimezone(UTC).isoformat()


def _is_number(v: object) -> bool:
    return isinstance(v, int | float) and not isinstance(v, bool)


@dataclass(frozen=True)
class QuotaObservation:
    """One kept event, already reduced to the allowed fields."""

    window: str
    used_percent: float | None
    resets_at: datetime | None
    received_at: datetime
    result_code: str
    received_count: int
    interval_s: float | None

    def log_fields(self, host: str) -> dict[str, Any]:
        """Exactly :data:`QUOTA_LOG_KEYS`, built from named fields only."""
        return {
            "source": SOURCE,
            "window": self.window,
            "used_percent": self.used_percent,
            "resets_at": _iso(self.resets_at),
            "observed_at": None,
            "received_at": _iso(self.received_at),
            "host": host,
            "result_code": self.result_code,
            "attribution": ATTRIBUTION_UNCONFIRMED,
            "received_count": self.received_count,
            "interval_s": self.interval_s,
        }


def reduce_rate_limit_info(
    info: Any, *, unit_confirmed: bool
) -> tuple[str, float | None, datetime | None, str] | None:
    """Reduce a ``RateLimitInfo`` to ``(window, used_percent, resets_at, result_code)``.

    ``None`` when the window is not one C1 keeps. Reads three named attributes only;
    ``raw`` and the overage fields are never touched.
    """
    window = getattr(info, "rate_limit_type", None)
    if not isinstance(window, str) or window not in QUOTA_WINDOWS:
        return None
    util = getattr(info, "utilization", None)
    resets = getattr(info, "resets_at", None)
    code = RESULT_OK
    resets_at: datetime | None = None
    if resets is None:
        code = RESULT_NO_FIELD
    elif _is_number(resets):
        try:
            resets_at = datetime.fromtimestamp(float(resets), tz=UTC)
        except (OverflowError, OSError, ValueError):
            code = RESULT_SCHEMA_MISMATCH
    else:
        code = RESULT_SCHEMA_MISMATCH
    used_percent: float | None = None
    if util is None:
        if code == RESULT_OK:
            code = RESULT_NO_FIELD
    elif not _is_number(util) or not unit_confirmed:
        code = RESULT_SCHEMA_MISMATCH
    elif 0 <= util <= 1:  # range-checked before float(): a huge int must not overflow
        used_percent = float(util) * 100.0
    else:
        code = RESULT_SCHEMA_MISMATCH
    if code == RESULT_SCHEMA_MISMATCH:
        used_percent = None
    return window, used_percent, resets_at, code


@dataclass
class QuotaTelemetry:
    """Per-session C1 collector. Built by :func:`quota_telemetry_from_env` at spawn."""

    host: str
    unit_confirmed: bool
    now: Callable[[], datetime] = field(default=lambda: datetime.now(UTC))
    _pending: list[QuotaObservation] = field(default_factory=list)
    _counts: dict[str, int] = field(default_factory=dict)
    _last_received: dict[str, datetime] = field(default_factory=dict)
    _turn_events: int = 0
    _turn_dropped: int = 0

    def on_rate_limit(self, event: Any) -> None:
        """Record one ``RateLimitEvent`` received during the drain. Never raises."""
        self._turn_events += 1
        try:
            reduced = reduce_rate_limit_info(
                getattr(event, "rate_limit_info", None), unit_confirmed=self.unit_confirmed
            )
        except Exception:  # an unexpected reduction failure is a dropped event, not a lost one
            self._turn_dropped += 1
            return
        try:
            if reduced is None:
                self._turn_dropped += 1
                return
            window, used_percent, resets_at, code = reduced
            received_at = self.now()
            count = self._counts.get(window, 0) + 1
            self._counts[window] = count
            prev = self._last_received.get(window)
            self._last_received[window] = received_at
            self._pending.append(
                QuotaObservation(
                    window=window,
                    used_percent=used_percent,
                    resets_at=resets_at,
                    received_at=received_at,
                    result_code=code,
                    received_count=count,
                    interval_s=None
                    if prev is None
                    else round((received_at - prev).total_seconds(), 3),
                )
            )
        except Exception:  # telemetry must never fail the turn; count it so events reconcile
            self._turn_dropped += 1
            return

    def _detach(self) -> tuple[list[QuotaObservation], int, int]:
        """Take this turn's state in constant time; formatting happens on the writer thread."""
        pending, self._pending = self._pending, []
        events, dropped = self._turn_events, self._turn_dropped
        self._turn_events = 0
        self._turn_dropped = 0
        return pending, events, dropped

    def _format(
        self, pending: list[QuotaObservation], events: int, dropped: int
    ) -> Iterator[Callable[[], str]]:
        """One thunk per line, yielded lazily, so the writer formats one at a time and checks
        its deadline between them."""
        host = self.host

        def event_line(o: QuotaObservation) -> Callable[[], str]:
            return lambda: (
                "quota-telemetry event "
                + " ".join(f"{k}={v}" for k, v in sorted(o.log_fields(host).items()))
            )

        def turn_line() -> str:
            return (
                f"quota-telemetry turn host={host} source={SOURCE} rate_limit_events={events} "
                f"kept={len(pending)} dropped={dropped}"
            )

        yield from (event_line(o) for o in pending)
        yield turn_line

    async def flush_after_turn(self, *, budget_s: float = POST_TURN_BUDGET_S) -> None:
        """Hand this turn's lines to the writer thread and wait at most ``budget_s``.

        Never raises. The deadline starts here and covers formatting and writing; past it the
        turn stops waiting and the writer discards what is left of the batch (see the module
        docstring for a write already in progress).
        """
        try:
            deadline = time.monotonic() + budget_s
            pending, events, dropped = self._detach()
            loop = asyncio.get_running_loop()
            done: asyncio.Future[None] = loop.create_future()

            def _settle_on_loop() -> None:
                if not done.done():
                    done.set_result(None)

            def _settle() -> None:
                with contextlib.suppress(RuntimeError):  # loop already closed
                    loop.call_soon_threadsafe(_settle_on_loop)

            def _build() -> Iterable[Callable[[], str]]:
                return self._format(pending, events, dropped)

            if not _submit((deadline, _build, _settle)):
                return  # queue full: the batch is dropped
            remaining = max(0.0, deadline - time.monotonic())
            await asyncio.wait_for(asyncio.shield(done), timeout=remaining)
        except Exception:  # includes TimeoutError: past the budget the lines are dropped
            return


__all__ = [
    "ATTRIBUTION_UNCONFIRMED",
    "ENV_HOST",
    "ENV_LOG",
    "MAX_QUEUED_BATCHES",
    "POST_TURN_BUDGET_S",
    "QUOTA_LOG_KEYS",
    "QUOTA_WINDOWS",
    "RESULT_CODES",
    "UTILIZATION_UNIT_CONFIRMED_SDK_VERSIONS",
    "QuotaObservation",
    "QuotaTelemetry",
    "quota_telemetry_from_env",
    "reduce_rate_limit_info",
    "sink_logger",
]
