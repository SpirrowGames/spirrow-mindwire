"""PR-4 D4-3: the B-7 usage sender (Bohr msg-13225 / msg-13228, Einstein rounds 10-11)."""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import precedent_usages as pu

HASH = "pv1:" + "c" * 64


def _row(msg_id: str, pid: str = "p-1", version: int | None = 1, **kw: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "kind": "decided",
        "ts": "2026-12-23T00:00:00Z",
        "project": "spirrow-mindwire",
        "thread": "T-x",
        "msg_id": msg_id,
        "author": "Heisenberg",
        "author_role": "implementer",
        "what": "w",
        "reason": f"r PRECEDENT: {pid}@v{version}",
        "precedent_citation": f"{pid}@v{version}",
        "precedent_id": pid,
        "precedent_version": version,
        "precedents_hash": HASH,
    }
    row.update(kw)
    return row


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    with path.open("a", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")


class _Server:
    """A B-7 receiver: keyed, ``replayed`` on the same record, scripted statuses per msg_id."""

    def __init__(self) -> None:
        self.rows: dict[tuple[Any, ...], Mapping[str, Any]] = {}
        self.calls: list[Mapping[str, Any]] = []
        self.script: dict[str, int | Exception] = {}

    def post(self, body: Mapping[str, Any]) -> tuple[int, Any]:
        self.calls.append(dict(body))
        scripted = self.script.get(body["msg_id"])
        if isinstance(scripted, Exception):
            raise scripted
        if scripted is not None:
            return scripted, None
        key = tuple(body[k] for k in ("project", "thread_id", "msg_id", "precedent_id", "version"))
        if key in self.rows:
            return (200, {"replayed": True}) if self.rows[key] == body else (409, None)
        self.rows[key] = dict(body)
        return 201, {"replayed": False}


@pytest.fixture
def paths(tmp_path: Path) -> tuple[Path, Path]:
    return tmp_path / "tier_c_decisions_log.jsonl", tmp_path / pu.CURSOR_FILENAME


def test_record_uses_b7_fields_and_the_cited_version(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1", version=2)])
    server = _Server()
    report = pu.send_pending(log, cursor, server.post)
    assert report.sent == 1
    assert server.calls == [
        {
            "project": "spirrow-mindwire",
            "thread_id": "T-x",
            "msg_id": "msg-1",
            "author": "Heisenberg",
            "precedent_id": "p-1",
            "version": 2,
            "precedents_hash": HASH,
        }
    ]


def test_resend_is_replayed_and_counted_once(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1")])
    server = _Server()
    pu.send_pending(log, cursor, server.post)
    cursor.unlink()  # a stop after magickit's accept but before the cursor was saved
    report = pu.send_pending(log, cursor, server.post)
    assert (report.sent, report.replayed) == (0, 1)
    assert len(server.rows) == 1


def test_transport_failure_leaves_the_cursor(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1"), _row("msg-2")])
    server = _Server()
    server.script["msg-1"] = pu.UsageTransportError("timed out")
    report = pu.send_pending(log, cursor, server.post)
    assert report.stopped is not None and "timed out" in report.stopped
    assert pu.read_cursor(cursor) == 0
    del server.script["msg-1"]
    assert pu.send_pending(log, cursor, server.post).sent == 2


@pytest.mark.parametrize("status", [401, 403, 429, 500, 503])
def test_non_record_failures_leave_the_cursor(paths: tuple[Path, Path], status: int) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1"), _row("msg-2")])
    server = _Server()
    server.script["msg-1"] = status
    report = pu.send_pending(log, cursor, server.post)
    assert report.stopped == f"HTTP {status}"
    assert pu.read_cursor(cursor) == 0
    assert [c["msg_id"] for c in server.calls] == ["msg-1"]


@pytest.mark.parametrize("status", [400, 409])
def test_record_rejection_skips_only_that_record(paths: tuple[Path, Path], status: int) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1"), _row("msg-2")])
    server = _Server()
    server.script["msg-1"] = status
    report = pu.send_pending(log, cursor, server.post)
    assert (report.rejected, report.sent, report.stopped) == (1, 1, None)
    assert pu.read_cursor(cursor) == log.stat().st_size
    assert pu.send_pending(log, cursor, server.post).rejected == 0  # not retried


def test_unsendable_and_unrelated_rows_are_passed_over(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(
        log,
        [
            {"kind": "decided", "author_role": "proposer", "msg_id": "msg-0"},  # no citation
            _row("msg-1", version=None),  # no version: B-7 has no key for it
            _row("msg-2", project=None),  # written before rows carried a project
            _row("msg-3", author_role="naysayer"),  # a violation, not a usage
            _row("msg-4"),
        ],
    )
    server = _Server()
    report = pu.send_pending(log, cursor, server.post)
    assert [c["msg_id"] for c in server.calls] == ["msg-4"]
    assert report.unsendable == 2


def test_partial_last_line_waits(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1")])
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_row("msg-2"))[:20])
    server = _Server()
    pu.send_pending(log, cursor, server.post)
    assert [c["msg_id"] for c in server.calls] == ["msg-1"]
    with log.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(_row("msg-2"))[20:] + "\n")
    pu.send_pending(log, cursor, server.post)
    assert [c["msg_id"] for c in server.calls] == ["msg-1", "msg-2"]


def test_cursor_past_the_end_restarts_and_replays(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1")])
    server = _Server()
    pu.send_pending(log, cursor, server.post)
    pu.write_cursor(cursor, 10_000)
    report = pu.send_pending(log, cursor, server.post)
    assert report.replayed == 1


def test_batch_limit(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row(f"msg-{i}") for i in range(5)])
    server = _Server()
    report = pu.send_pending(log, cursor, server.post, max_records=2)
    assert (report.sent, report.stopped) == (2, "batch limit")
    assert pu.send_pending(log, cursor, server.post, max_records=10).sent == 3


@pytest.mark.parametrize("value", [None, "", "off", "1", "yes"])
def test_switch_off_sends_nothing(tmp_path: Path, value: str | None) -> None:
    _write(tmp_path / "tier_c_decisions_log.jsonl", [_row("msg-1")])
    server = _Server()
    env = {} if value is None else {pu.ENV_SWITCH: value}
    assert pu.send_if_enabled(tmp_path, environ=env, poster=server.post) is None
    assert server.calls == []
    assert not (tmp_path / pu.CURSOR_FILENAME).exists()


def test_switch_on_sends(tmp_path: Path) -> None:
    _write(tmp_path / "tier_c_decisions_log.jsonl", [_row("msg-1")])
    server = _Server()
    report = pu.send_if_enabled(tmp_path, environ={pu.ENV_SWITCH: " ON "}, poster=server.post)
    assert report is not None and report.sent == 1


def test_switch_on_without_base_url_stops(tmp_path: Path) -> None:
    report = pu.send_if_enabled(tmp_path, environ={pu.ENV_SWITCH: "on"})
    assert report is not None and report.stopped == f"{pu.ENV_BASE_URL} unset"


def test_http_poster_posts_to_the_b7_path() -> None:
    import httpx

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"replayed": True})

    post = pu.http_poster("http://magickit.test/", transport=httpx.MockTransport(handler))
    status, answer = post({"msg_id": "m"})
    assert (status, answer) == (200, {"replayed": True})
    assert str(seen[0].url) == "http://magickit.test/v1/precedents/usages"
    assert seen[0].method == "POST" and json.loads(seen[0].content) == {"msg_id": "m"}


def test_http_poster_never_uses_the_environment_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    import httpx

    seen: list[Any] = []
    real = httpx.AsyncClient

    def spy(**kw: Any) -> httpx.AsyncClient:
        seen.append(kw.get("trust_env"))
        return real(**kw)

    monkeypatch.setattr(httpx, "AsyncClient", spy)
    transport = httpx.MockTransport(lambda r: httpx.Response(200, json={}))
    pu.http_poster("http://magickit.test", transport=transport)({"msg_id": "m"})
    assert seen == [False]


def test_http_poster_transport_error() -> None:
    import httpx

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("slow", request=request)

    with pytest.raises(pu.UsageTransportError):
        pu.http_poster("http://magickit.test", transport=httpx.MockTransport(handler))(
            {"msg_id": "m"}
        )


def test_http_poster_cuts_a_trickling_response_at_the_deadline() -> None:
    # PR #736 gate round 2, Obj-2-1: a real server that sends a body chunk every 0.2 s for
    # 10 s never trips httpx's per-operation timeout; the overall deadline must cut it.
    import http.server
    import threading
    import time

    stop = threading.Event()

    class Trickle(http.server.BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers.get("Content-Length", "0")))
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"replayed": false')
            self.wfile.flush()
            end = time.monotonic() + 10
            try:
                while time.monotonic() < end and not stop.is_set():
                    time.sleep(0.2)
                    self.wfile.write(b" ")
                    self.wfile.flush()
            except OSError:
                pass  # the client closed the connection: what the deadline should do

        def log_message(self, *args: Any) -> None:
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Trickle)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{server.server_address[1]}"
        post = pu.http_poster(url, timeout=20.0, deadline=time.monotonic() + 1.0)
        started = time.monotonic()
        with pytest.raises(pu.UsageTransportError):
            post({"msg_id": "m"})
        assert time.monotonic() - started < 3.0
    finally:
        stop.set()
        server.shutdown()
        server.server_close()


def test_send_precedent_usages_never_raises(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import asyncio

    from spirrow_mindwire.loop_runner import send_precedent_usages

    def boom(state_dir: Path, **_: Any) -> pu.SendReport | None:
        raise OSError("disk")

    asyncio.run(send_precedent_usages(tmp_path, send=boom))
    assert "send pass failed" in caplog.text

    seen: list[Path] = []

    def ok(state_dir: Path, **_: Any) -> pu.SendReport | None:
        seen.append(state_dir)
        return pu.SendReport(sent=1)

    asyncio.run(send_precedent_usages(tmp_path, send=ok))
    assert seen == [tmp_path]


# --------------------------------------------------------------------------- #
# PR #736 gate round 1: lifetime (Obj-1-1) and the shared cursor (Obj-1-3)
# --------------------------------------------------------------------------- #


def test_no_post_starts_after_cancel_or_deadline(paths: tuple[Path, Path]) -> None:
    import threading
    import time

    log, cursor = paths
    _write(log, [_row("msg-1"), _row("msg-2")])
    server = _Server()
    cancel = threading.Event()

    def post_then_cancel(body: Mapping[str, Any]) -> tuple[int, Any]:
        cancel.set()  # the run's budget runs out while the first POST is in flight
        return server.post(body)

    report = pu.send_pending(log, cursor, post_then_cancel, cancel=cancel)
    assert [c["msg_id"] for c in server.calls] == ["msg-1"]
    assert report.stopped == "cancelled"
    first = pu.read_cursor(cursor)
    assert first > 0

    report = pu.send_pending(log, cursor, server.post, deadline=time.monotonic() + 0.5)
    assert report.stopped == "deadline"
    assert [c["msg_id"] for c in server.calls] == ["msg-1"]
    assert pu.read_cursor(cursor) == first


def test_cancelled_pass_starts_no_further_post(tmp_path: Path) -> None:
    import asyncio
    import threading

    from spirrow_mindwire.loop_runner import send_precedent_usages

    log = tmp_path / "tier_c_decisions_log.jsonl"
    _write(log, [_row("msg-1"), _row("msg-2")])
    server = _Server()
    in_post = threading.Event()
    release = threading.Event()

    def slow_post(body: Mapping[str, Any]) -> tuple[int, Any]:
        in_post.set()
        release.wait(5)
        return server.post(body)

    finished = threading.Event()

    def send(state_dir: Path, **kw: Any) -> pu.SendReport | None:
        try:
            return pu.send_if_enabled(
                state_dir, environ={pu.ENV_SWITCH: "on"}, poster=slow_post, **kw
            )
        finally:
            finished.set()

    async def _run() -> None:
        task = asyncio.create_task(send_precedent_usages(tmp_path, send=send))
        await asyncio.to_thread(in_post.wait, 5)
        task.cancel()
        try:
            with __import__("contextlib").suppress(asyncio.CancelledError):
                await task
        finally:
            # Released here, not after asyncio.run: asyncio.run waits for its executor's
            # worker, which is blocked on this event (gate round 2, advisory 4).
            release.set()

    asyncio.run(_run())
    assert finished.wait(5)
    assert [c["msg_id"] for c in server.calls] == ["msg-1"]


def test_unreadable_cursor_replays_from_the_top(paths: tuple[Path, Path]) -> None:
    log, cursor = paths
    _write(log, [_row("msg-1")])
    server = _Server()
    pu.send_pending(log, cursor, server.post)
    for garbage in ("{not json", "[]", '{"offset": "x"}', ""):
        cursor.write_text(garbage, encoding="utf-8")
        assert pu.read_cursor(cursor) == 0
        report = pu.send_pending(log, cursor, server.post)
        assert report.replayed == 1 and report.sent == 0


def test_cursor_write_leaves_no_temporary_file(paths: tuple[Path, Path]) -> None:
    _, cursor = paths
    pu.write_cursor(cursor, 5)
    pu.write_cursor(cursor, 9)
    assert pu.read_cursor(cursor) == 9
    assert sorted(p.name for p in cursor.parent.iterdir()) == [cursor.name]


def test_second_pass_skips_while_locked(tmp_path: Path) -> None:
    from spirrow_mindwire.stall_ledger.lock import LedgerLock

    _write(tmp_path / "tier_c_decisions_log.jsonl", [_row("msg-1")])
    server = _Server()
    holder = LedgerLock(tmp_path / pu.LOCK_FILENAME)
    assert holder.acquire({"pid": 0})
    try:
        report = pu.send_if_enabled(tmp_path, environ={pu.ENV_SWITCH: "on"}, poster=server.post)
        assert report is not None and report.stopped == "locked"
        assert server.calls == []
    finally:
        holder.release()
    report = pu.send_if_enabled(tmp_path, environ={pu.ENV_SWITCH: "on"}, poster=server.post)
    assert report is not None and report.sent == 1


def test_already_cancelled_backlog_reads_nothing(paths: tuple[Path, Path]) -> None:
    # PR #736 gate round 2, Obj-2-2: a historical backlog of unrelated and pre-PR-4 rows must
    # not be walked (one cursor write per row) once the pass is cancelled or past its deadline.
    import threading
    import time

    log, cursor = paths
    backlog = [{"kind": "other", "n": i} for i in range(500)]
    backlog += [_row(f"old-{i}", project=None) for i in range(500)]
    _write(log, [*backlog, _row("msg-1")])
    cancel = threading.Event()
    cancel.set()
    server = _Server()
    report = pu.send_pending(log, cursor, server.post, cancel=cancel)
    assert report.stopped == "cancelled" and report.unsendable == 0
    assert not cursor.exists() and server.calls == []
    report = pu.send_pending(log, cursor, server.post, deadline=time.monotonic())
    assert report.stopped == "deadline" and not cursor.exists()


def test_cancel_mid_backlog_saves_only_the_lines_handled(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    log, cursor = paths
    _write(log, [{"kind": "other", "n": i} for i in range(10)] + [_row("msg-1")])
    cancel = threading.Event()
    writes: list[int] = []
    real_write = pu.write_cursor

    def recording_write(path: Path, offset: int) -> None:
        writes.append(offset)
        real_write(path, offset)

    monkeypatch.setattr(pu, "write_cursor", recording_write)
    real_loads = json.loads
    seen = {"n": 0}

    def counting_loads(line: Any) -> Any:
        seen["n"] += 1
        if seen["n"] == 3:
            cancel.set()
        return real_loads(line)

    monkeypatch.setattr(json, "loads", counting_loads)
    server = _Server()
    report = pu.send_pending(log, cursor, server.post, cancel=cancel)
    assert report.stopped == "cancelled" and server.calls == []
    first_three = sum(len(line) for line in log.read_bytes().splitlines(keepends=True)[:3])
    assert writes == [first_three]  # one write when the pass ends, not one per line


# --------------------------------------------------------------------------- #
# PR #736 gate round 3: the last check before dispatch (Obj-3-1), the POST's whole lifetime
# (Obj-3-2)
# --------------------------------------------------------------------------- #


def test_cancel_during_record_preparation_starts_no_post(
    paths: tuple[Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading
    import time

    log, cursor = paths
    _write(log, [{"kind": "other"}, _row("msg-1")])
    cancel = threading.Event()
    real_write = pu.write_cursor

    def cancelling_write(path: Path, offset: int) -> None:
        cancel.set()  # the budget runs out while the skipped line is being saved
        real_write(path, offset)

    monkeypatch.setattr(pu, "write_cursor", cancelling_write)
    server = _Server()
    report = pu.send_pending(log, cursor, server.post, cancel=cancel)
    assert report.stopped == "cancelled" and server.calls == []

    cursor.unlink()

    def slow_write(path: Path, offset: int) -> None:
        time.sleep(0.4)  # the cursor write eats the time that was left
        real_write(path, offset)

    monkeypatch.setattr(pu, "write_cursor", slow_write)
    report = pu.send_pending(log, cursor, server.post, deadline=time.monotonic() + 1.2)
    assert report.stopped == "deadline" and server.calls == []


def test_http_poster_exhausted_budget_sends_nothing() -> None:
    import time

    import httpx

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    post = pu.http_poster(
        "http://magickit.test",
        deadline=time.monotonic() - 1.0,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(pu.UsageTransportError):
        post({"msg_id": "m"})
    assert seen == []


def _slow_setup_client(monkeypatch: pytest.MonkeyPatch, setup_s: float) -> None:
    import time

    import httpx

    real = httpx.AsyncClient

    class SlowSetup(real):  # type: ignore[misc, valid-type]
        def __init__(self, **kw: Any) -> None:
            time.sleep(setup_s)  # client setup takes part of the budget, or all of it
            super().__init__(**kw)

    monkeypatch.setattr(httpx, "AsyncClient", SlowSetup)


def test_http_poster_budget_counts_client_setup(monkeypatch: pytest.MonkeyPatch) -> None:
    # Observed inside the request thread, not through the outer wait: the hanging request is
    # cancelled at the absolute deadline, not 1.0 s after a 0.6 s setup (gate round 4, adv. 2).
    import asyncio
    import time

    import httpx

    cancelled_at: list[float] = []

    async def hang(request: httpx.Request) -> httpx.Response:
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled_at.append(time.monotonic())
            raise
        return httpx.Response(200, json={})

    _slow_setup_client(monkeypatch, 0.6)
    deadline = time.monotonic() + 1.0
    post = pu.http_poster(
        "http://magickit.test", deadline=deadline, transport=httpx.MockTransport(hang)
    )
    with pytest.raises(pu.UsageTransportError):
        post({"msg_id": "m"})
    _wait_for_request_thread()
    assert len(cancelled_at) == 1
    assert cancelled_at[0] < deadline + 0.15  # the old relative limit would cancel at ~1.6 s


def test_http_poster_setup_past_the_budget_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import time

    import httpx

    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={})

    _slow_setup_client(monkeypatch, 0.5)
    post = pu.http_poster(
        "http://magickit.test",
        deadline=time.monotonic() + 0.3,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(pu.UsageTransportError):
        post({"msg_id": "m"})
    _wait_for_request_thread()
    assert seen == []  # the post-setup exhaustion branch: nothing dispatched


def test_outer_wait_never_passes_the_deadline() -> None:
    import time

    now = time.monotonic()
    assert pu._outer_wait(now - 5) == 0.0
    wait = pu._outer_wait(now + 2.0)
    assert 0.0 < wait <= 2.0  # what is left, with no grace added


def test_send_pass_with_a_stuck_resolver_releases_the_lock_by_the_deadline(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Through the lock-owning sender (send_if_enabled), not the poster alone (round 4, Obj-1).
    import socket
    import threading
    import time

    _write(tmp_path / "tier_c_decisions_log.jsonl", [_row("msg-1")])
    release = threading.Event()
    entered = threading.Event()

    def stuck_getaddrinfo(*args: Any, **kw: Any) -> Any:
        entered.set()
        release.wait(10)
        raise socket.gaierror("stuck resolver released")

    monkeypatch.setattr(socket, "getaddrinfo", stuck_getaddrinfo)
    env = {pu.ENV_SWITCH: "on", pu.ENV_BASE_URL: "http://magickit.invalid:1"}
    try:
        deadline = time.monotonic() + 1.5
        report = pu.send_if_enabled(tmp_path, environ=env, deadline=deadline)
        returned = time.monotonic()
        assert report is not None and report.stopped is not None
        assert report.stopped.startswith("transport")
        assert returned <= deadline + 0.1  # lock released by the deadline, no grace past it
        assert entered.is_set()  # the failure came from the stalled resolver, not an early one
        server = _Server()
        again = pu.send_if_enabled(tmp_path, environ=env, poster=server.post)
        assert again is not None and again.stopped != "locked"
        assert [c["msg_id"] for c in server.calls] == ["msg-1"]
    finally:
        release.set()
        _wait_for_request_thread()


def _wait_for_request_thread() -> None:
    import time

    end = time.monotonic() + 10
    while pu._RequestThread.inflight is not None and not pu._RequestThread.inflight.done():
        assert time.monotonic() < end
        time.sleep(0.05)


def test_http_poster_stuck_resolver_is_left_behind(monkeypatch: pytest.MonkeyPatch) -> None:
    import socket
    import threading
    import time

    release = threading.Event()
    real_getaddrinfo = socket.getaddrinfo

    def stuck_getaddrinfo(*args: Any, **kw: Any) -> Any:
        release.wait(10)  # a resolver that cancellation cannot interrupt
        raise socket.gaierror("stuck resolver released")

    monkeypatch.setattr(socket, "getaddrinfo", stuck_getaddrinfo)
    try:
        post = pu.http_poster("http://magickit.invalid:1", deadline=time.monotonic() + 1.0)
        started = time.monotonic()
        with pytest.raises(pu.UsageTransportError):
            post({"msg_id": "m"})
        assert time.monotonic() - started < 1.1  # back by the deadline, no grace past it
        started = time.monotonic()
        with pytest.raises(pu.UsageTransportError, match="still running"):
            pu.http_poster("http://magickit.invalid:1")({"msg_id": "m"})
        assert time.monotonic() - started < 0.5  # no second request thread
    finally:
        release.set()
        monkeypatch.setattr(socket, "getaddrinfo", real_getaddrinfo)
        _wait_for_request_thread()
