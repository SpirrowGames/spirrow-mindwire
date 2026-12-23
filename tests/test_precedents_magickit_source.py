"""PR-4 D4-1 / D4-2: the magickit precedents source and magickit's B-5 ``pv1`` hash.

Thread T-discretion-precedents-inject-into-role-turns, Bohr msg-13225 (PR-4 design), Einstein
round 10 go. B-5's formula is magickit msg-2312 (kept by msg-2314); the response shape is
magickit msg-2496.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import precedents as prec
from spirrow_mindwire.value_objects import Role

PROJECT = "spirrow-mindwire"


def _mk(pid: str, kind: str = "no_ask", **kw: Any) -> dict[str, Any]:
    narrows = {"no_ask": "rule_2", "ask": "none", "no_human_task": "rule_4"}[kind]
    row: dict[str, Any] = {
        "precedent_id": pid,
        "version": 1,
        "kind": kind,
        "narrows": narrows,
        "principle": f"principle of {pid}",
        "applies_when": [f"applies {pid}"],
        "does_not_apply_when": [f"not {pid}"],
    }
    row.update(kw)
    return row


def _payload(rows: list[dict[str, Any]], *, project: str = PROJECT, **kw: Any) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": True,
        "project": project,
        "precedents": rows,
        "precedents_hash": prec.magickit_precedents_hash(project, rows),
        "invariant": "第 1・3・6 条に当たる件は、判例があっても人に聞く",
    }
    out.update(kw)
    return out


class _FakeMcp:
    def __init__(self, payload: Any = None, *, exc: Exception | None = None, delay: float = 0.0):
        self.payload = payload
        self.exc = exc
        self.delay = delay
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.exc is not None:
            raise self.exc
        return self.payload


# --------------------------------------------------------------------------- #
# B-5 hash
# --------------------------------------------------------------------------- #


def test_b5_hash_matches_the_formula_written_out_by_hand() -> None:
    # The serialisation is spelled out literally here, from magickit msg-2312, so a change to
    # any rule (keys, order, wrapper, separators, ensure_ascii) changes the expected bytes.
    rows = [_mk("b-2", principle=" 裁量でよい\u3000"), _mk("a-1", kind="ask")]
    expected_text = (
        '{"precedents":['
        '{"applies_when":["applies a-1"],"does_not_apply_when":["not a-1"],"kind":"ask",'
        '"narrows":"none","precedent_id":"a-1","principle":"principle of a-1","version":1},'
        '{"applies_when":["applies b-2"],"does_not_apply_when":["not b-2"],"kind":"no_ask",'
        '"narrows":"rule_2","precedent_id":"b-2","principle":"裁量でよい","version":1}'
        '],"project":"spirrow-mindwire"}'
    )
    expected = "pv1:" + hashlib.sha256(expected_text.encode("utf-8")).hexdigest()
    assert prec.magickit_precedents_hash(PROJECT, rows) == expected


def test_b5_hash_ignores_projects_and_keeps_list_order() -> None:
    base = _mk("a", applies_when=["x", "y"])
    assert prec.magickit_precedents_hash(PROJECT, [base]) == prec.magickit_precedents_hash(
        PROJECT, [{**base, "projects": ["other"], "status": "active"}]
    )
    swapped = _mk("a", applies_when=["y", "x"])
    assert prec.magickit_precedents_hash(PROJECT, [base]) != prec.magickit_precedents_hash(
        PROJECT, [swapped]
    )


def test_b5_hash_nfc_normalises() -> None:
    decomposed = _mk("a", principle="e\u0301")
    composed = _mk("a", principle="\u00e9")
    assert prec.magickit_precedents_hash(PROJECT, [decomposed]) == prec.magickit_precedents_hash(
        PROJECT, [composed]
    )


def test_b5_hash_is_defined_for_an_empty_set_and_depends_on_project() -> None:
    empty = prec.magickit_precedents_hash(PROJECT, [])
    assert prec.is_pv1_hash(empty)
    text = json.dumps({"project": PROJECT, "precedents": []}, sort_keys=True, separators=(",", ":"))
    assert empty == "pv1:" + hashlib.sha256(text.encode()).hexdigest()
    assert empty != prec.magickit_precedents_hash("other", [])


def test_is_pv1_hash() -> None:
    assert prec.is_pv1_hash("pv1:" + "0" * 64)
    assert not prec.is_pv1_hash("0" * 64)
    assert not prec.is_pv1_hash("pv1:" + "A" * 64)
    assert not prec.is_pv1_hash(None)


# --------------------------------------------------------------------------- #
# adapt_magickit_payload
# --------------------------------------------------------------------------- #


def test_adapt_fills_status_and_projects_and_passes_check_set() -> None:
    rows = [_mk("a"), _mk("b", kind="ask")]
    raw = prec.adapt_magickit_payload(_payload(rows), PROJECT)
    assert raw.magickit_hash == prec.magickit_precedents_hash(PROJECT, rows)
    checked = prec.check_set(raw, PROJECT)
    assert [r["precedent_id"] for r in checked] == ["a", "b"]
    assert all(r["projects"] == [PROJECT] for r in checked)


def test_adapt_hash_mismatch_raises_mismatch() -> None:
    payload = _payload([_mk("a")])
    payload["precedents"][0]["principle"] = "tampered"
    with pytest.raises(prec.PrecedentHashMismatchError):
        prec.adapt_magickit_payload(payload, PROJECT)


@pytest.mark.parametrize(
    "mutate",
    [
        lambda p: p.update(project="other"),
        lambda p: p.update(precedents="nope"),
        lambda p: p.update(precedents_hash="0" * 64),
        lambda p: p["precedents"][0].pop("kind"),
        lambda p: p["precedents"].append("row"),
    ],
    ids=["wrong-project", "not-a-list", "bare-hash", "missing-key", "non-object-row"],
)
def test_adapt_shape_faults_are_invalid(mutate: Any) -> None:
    payload = _payload([_mk("a")])
    mutate(payload)
    with pytest.raises(prec.InvalidPrecedentSetError):
        prec.adapt_magickit_payload(payload, PROJECT)


def test_adapt_not_an_object_is_invalid() -> None:
    with pytest.raises(prec.InvalidPrecedentSetError):
        prec.adapt_magickit_payload(["x"], PROJECT)


def test_adapt_ok_false_is_unavailable() -> None:
    with pytest.raises(prec.PrecedentSourceUnavailableError):
        prec.adapt_magickit_payload({"ok": False, "error": "x"}, PROJECT)


# --------------------------------------------------------------------------- #
# MagickitPrecedentSource through the injector
# --------------------------------------------------------------------------- #


def _prepare(source: Any, tmp_path: Path) -> prec.PreparedPrecedents:
    injector = prec.PrecedentsInjector(source, tmp_path)
    return injector.prepare(
        project=PROJECT, thread_id="T-x", trigger_msg_id="msg-1", role=Role.PROPOSER
    )


def _log_rows(tmp_path: Path) -> list[dict[str, Any]]:
    text = (tmp_path / prec.FETCH_LOG_FILENAME).read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def test_source_calls_the_tool_with_the_project_and_injects(tmp_path: Path) -> None:
    mcp = _FakeMcp(_payload([_mk("a")]))
    prepared = _prepare(prec.MagickitPrecedentSource(mcp), tmp_path)
    assert mcp.calls == [(prec.PRECEDENTS_TOOL, {"project": PROJECT})]
    assert prepared.state is prec.FetchState.OK
    assert prepared.notice is not None and "principle of a" in prepared.notice


def test_source_works_inside_a_running_event_loop(tmp_path: Path) -> None:
    # The conductor calls prepare() from inside its own event loop.
    mcp = _FakeMcp(_payload([_mk("a")]))

    async def _inside() -> prec.PreparedPrecedents:
        return _prepare(prec.MagickitPrecedentSource(mcp), tmp_path)

    assert asyncio.run(_inside()).state is prec.FetchState.OK


def test_source_transport_failure_is_unavailable_and_logged(tmp_path: Path) -> None:
    mcp = _FakeMcp(exc=RuntimeError("connect refused"))
    prepared = _prepare(prec.MagickitPrecedentSource(mcp), tmp_path)
    assert prepared.state is prec.FetchState.UNAVAILABLE
    assert prepared.notice is None
    (row,) = _log_rows(tmp_path)
    assert row["state"] == "unavailable" and "connect refused" in row["reason"]


def test_source_timeout_is_unavailable(tmp_path: Path) -> None:
    mcp = _FakeMcp(_payload([_mk("a")]), delay=2.0)
    started = time.monotonic()
    prepared = _prepare(prec.MagickitPrecedentSource(mcp, timeout_s=0.2), tmp_path)
    assert time.monotonic() - started < 1.5
    assert prepared.state is prec.FetchState.UNAVAILABLE
    assert prepared.reason is not None and "timed out" in prepared.reason


def test_source_hash_mismatch_drops_the_whole_set_and_logs(tmp_path: Path) -> None:
    payload = _payload([_mk("a"), _mk("b")])
    payload["precedents"][1]["version"] = 2
    prepared = _prepare(prec.MagickitPrecedentSource(_FakeMcp(payload)), tmp_path)
    assert prepared.state is prec.FetchState.HASH_MISMATCH
    assert prepared.notice is None
    assert prepared.marker == "<!-- precedents: state=hash_mismatch -->"
    (row,) = _log_rows(tmp_path)
    assert row["state"] == "hash_mismatch" and row["set_hash"] is None


def test_source_invalid_row_drops_the_whole_set(tmp_path: Path) -> None:
    rows = [_mk("a"), _mk("b", narrows="rule_1")]
    prepared = _prepare(prec.MagickitPrecedentSource(_FakeMcp(_payload(rows))), tmp_path)
    assert prepared.state is prec.FetchState.INVALID
    assert prepared.notice is None


def test_source_empty_set_is_empty(tmp_path: Path) -> None:
    prepared = _prepare(prec.MagickitPrecedentSource(_FakeMcp(_payload([]))), tmp_path)
    assert prepared.state is prec.FetchState.EMPTY


def test_source_never_reuses_the_previous_turn(tmp_path: Path) -> None:
    mcp = _FakeMcp(_payload([_mk("a")]))
    source = prec.MagickitPrecedentSource(mcp)
    assert _prepare(source, tmp_path).state is prec.FetchState.OK
    mcp.exc = RuntimeError("down")
    second = _prepare(source, tmp_path)
    assert second.state is prec.FetchState.UNAVAILABLE and second.notice is None
    assert len(mcp.calls) == 2


@pytest.mark.parametrize(
    ("value", "live"),
    [(None, False), ("", False), ("off", False), ("1", False), ("on", True), (" ON ", True)],
)
def test_precedents_source_switch(value: str | None, live: bool) -> None:
    from spirrow_mindwire.loop_runner import PRECEDENTS_FETCH_ENV, precedents_source

    env = {} if value is None else {PRECEDENTS_FETCH_ENV: value}
    source = precedents_source(_FakeMcp(), env)
    assert isinstance(source, prec.MagickitPrecedentSource) is live
    assert isinstance(source, prec.NoPrecedentSource) is not live


def test_marker_carries_the_whole_set_pv1_hash_when_only_part_is_injected(tmp_path: Path) -> None:
    # Obj-10-3: a set too large for the cap, so only part of it is injected. The marker's and
    # the log's set hash must be magickit's pv1 hash of the WHOLE set, never the subset's.
    rows = [_mk(f"p-{i:02d}", principle="長い原則の文。" * 40) for i in range(12)]
    payload = _payload(rows)
    prepared = _prepare(prec.MagickitPrecedentSource(_FakeMcp(payload)), tmp_path)
    assert prepared.state is prec.FetchState.OK
    assert prepared.omitted_count > 0
    assert prepared.set_hash == payload["precedents_hash"]
    assert prepared.injected_hash is not None and prepared.set_hash is not None
    assert prepared.injected_hash != prepared.set_hash.removeprefix("pv1:")
    marker = prec.parse_precedents_marker(prepared.marker or "")
    assert marker is not None and marker.set_hash == payload["precedents_hash"]
    assert prec.marker_fields(marker)["precedents_hash"] == payload["precedents_hash"]
    (row,) = _log_rows(tmp_path)
    assert row["set_hash"] == payload["precedents_hash"]
    # The injected subset's snapshot still rebuilds the block the role was given.
    assert prec.rebuild_notice(tmp_path, row) == prepared.notice


class _SlowMcp:
    """Answers after ``delay`` seconds and records whether its call was cancelled."""

    def __init__(self, payload: Any, delay: float) -> None:
        self.payload = payload
        self.delay = delay
        self.cancelled = 0

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        try:
            await asyncio.sleep(self.delay)
        except asyncio.CancelledError:
            self.cancelled += 1
            raise
        return self.payload


def test_timed_out_worker_is_cancelled_and_never_reaches_the_next_turn(tmp_path: Path) -> None:
    # Einstein round 11, advisory 1: the worker cancels its own call at the timeout (it does not
    # keep running), and a later turn reads its own answer, never the late one.
    late = _payload([_mk("late")])
    slow = _SlowMcp(late, delay=5.0)
    started = time.monotonic()
    first = _prepare(prec.MagickitPrecedentSource(slow, timeout_s=0.2), tmp_path)
    assert time.monotonic() - started < 2.0
    assert first.state is prec.FetchState.UNAVAILABLE
    assert slow.cancelled == 1
    fresh = _FakeMcp(_payload([_mk("fresh")]))
    second = _prepare(prec.MagickitPrecedentSource(fresh), tmp_path)
    assert second.notice is not None
    assert "principle of fresh" in second.notice and "principle of late" not in second.notice


# --------------------------------------------------------------------------- #
# PR #736 gate round 1: ID types (Obj-1-4), worker bound (Obj-1-2), real client (Obj-1-5)
# --------------------------------------------------------------------------- #


def test_adapt_mixed_type_ids_are_invalid(tmp_path: Path) -> None:
    rows = [_mk("a"), _mk("b")]
    rows[1]["precedent_id"] = None
    payload = _payload([_mk("a")])
    payload["precedents"] = rows
    with pytest.raises(prec.InvalidPrecedentSetError):
        prec.adapt_magickit_payload(payload, PROJECT)
    prepared = _prepare(prec.MagickitPrecedentSource(_FakeMcp(payload)), tmp_path)
    assert prepared.state is prec.FetchState.INVALID


class _StubbornMcp:
    """A tool call that swallows its cancellation and keeps its worker busy."""

    def __init__(self, hold_s: float) -> None:
        self.hold_s = hold_s
        self.calls = 0

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls += 1
        deadline = time.monotonic() + self.hold_s
        while time.monotonic() < deadline:
            try:
                await asyncio.sleep(0.05)
            except asyncio.CancelledError:
                continue
        return None


def test_a_worker_that_ignores_cancellation_blocks_new_workers_not_turns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    monkeypatch.setattr(prec, "_WORKER_GRACE_S", 0.1)
    stubborn = _StubbornMcp(hold_s=1.5)
    before = threading.active_count()
    first = _prepare(prec.MagickitPrecedentSource(stubborn, timeout_s=0.1), tmp_path)
    assert first.state is prec.FetchState.UNAVAILABLE
    fresh = _FakeMcp(_payload([_mk("fresh")]))
    for _ in range(3):
        started = time.monotonic()
        blocked = _prepare(prec.MagickitPrecedentSource(fresh), tmp_path)
        assert time.monotonic() - started < 0.5
        assert blocked.state is prec.FetchState.UNAVAILABLE
    assert fresh.calls == []  # no replacement worker was started
    assert threading.active_count() <= before + 1
    deadline = time.monotonic() + 5
    while prec.MagickitPrecedentSource._inflight is not None and not (
        prec.MagickitPrecedentSource._inflight.done()
    ):
        assert time.monotonic() < deadline
        time.sleep(0.05)
    after = _prepare(prec.MagickitPrecedentSource(fresh), tmp_path)
    assert after.state is prec.FetchState.OK
    assert stubborn.calls == 1


def test_production_mcp_client_reads_across_loops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The daemon's real client, with its normal per-call transport + ClientSession lifecycle,
    # over an in-memory transport to a real MCP server: used once on the "conductor" loop,
    # then by two live-source fetches on worker loops from inside that loop.
    from contextlib import asynccontextmanager

    import anyio
    from mcp.server.fastmcp import FastMCP
    from mcp.shared.memory import create_client_server_memory_streams

    from spirrow_mindwire.magickit import client as mk

    payload = _payload([_mk("a")])
    server = FastMCP("magickit-stub")
    served: list[str] = []

    @server.tool(name=prec.PRECEDENTS_TOOL)
    def precedents_active(project: str) -> dict[str, Any]:
        served.append(project)
        return payload

    @server.tool(name="ping")
    def ping() -> dict[str, Any]:
        return {"ok": True}

    @asynccontextmanager
    async def memory_transport(url: str, *a: Any, **kw: Any) -> Any:
        async with (
            create_client_server_memory_streams() as (client_streams, server_streams),
            anyio.create_task_group() as tg,
        ):
            low = server._mcp_server
            tg.start_soon(
                lambda: low.run(
                    server_streams[0], server_streams[1], low.create_initialization_options()
                )
            )
            yield client_streams[0], client_streams[1], None
            tg.cancel_scope.cancel()

    monkeypatch.setattr(mk, "streamablehttp_client", memory_transport)
    mcp = mk.StreamableHttpChatroomMcp("http://magickit.invalid/mcp")

    async def _conductor_loop() -> list[prec.PreparedPrecedents]:
        assert await mcp.call_tool("ping", {}) == {"ok": True}
        source = prec.MagickitPrecedentSource(mcp)
        return [_prepare(source, tmp_path), _prepare(source, tmp_path)]

    results = asyncio.run(_conductor_loop())
    assert [r.state for r in results] == [prec.FetchState.OK, prec.FetchState.OK]
    assert served == [PROJECT, PROJECT]
    assert all(r.notice is not None and "principle of a" in r.notice for r in results)


def test_failed_worker_start_does_not_block_later_fetches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PR #736 gate round 2, Obj-2-3: a Thread.start that fails (thread exhaustion) must not
    # leave an orphan in-flight future that makes every later fetch unavailable.
    import threading

    real_start = threading.Thread.start
    fails = {"n": 1}

    def flaky_start(self: threading.Thread) -> None:
        if self.name == "precedents-fetch" and fails["n"]:
            fails["n"] -= 1
            raise RuntimeError("can't start new thread")
        real_start(self)

    monkeypatch.setattr(threading.Thread, "start", flaky_start)
    mcp = _FakeMcp(_payload([_mk("a")]))
    first = _prepare(prec.MagickitPrecedentSource(mcp), tmp_path)
    assert first.state is prec.FetchState.UNAVAILABLE
    after = _prepare(prec.MagickitPrecedentSource(mcp), tmp_path)
    assert after.state is prec.FetchState.OK
    assert len(mcp.calls) == 1
