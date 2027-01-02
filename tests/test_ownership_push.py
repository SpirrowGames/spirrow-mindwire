"""Stage B ownership push — T-conductor-pushes-ownership-evidence (msg-13573 … msg-13581)."""

from __future__ import annotations

import asyncio
import json
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire import ownership_push, pr_ownership
from spirrow_mindwire.conductor.gate_records import RELAY_AUTHOR, render_relay_heading
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.ownership_push import (
    LIST_LIMIT,
    SNAPSHOT_MAX_RECORDS,
    OwnershipRecord,
    PutResult,
    ScanResult,
    State,
    iso_z,
    record_from_payload,
    scan,
    send,
)
from spirrow_mindwire.pr_ownership import ThreadRead, collect
from spirrow_mindwire.value_objects import Role

ROSTER = {"Bohr": Role.PROPOSER, "Heisenberg": Role.IMPLEMENTER, "Einstein": Role.NAYSAYER}
PR = "SpirrowGames/spirrow-playproof#249"
OTHER = "SpirrowGames/spirrow-playproof#250"
HEAD = "a" * 40
EXAMPLES = Path(__file__).parent / "data" / "ownership_records" / "examples.json"
#: C1 ``_ISO_Z_RE`` (magickit a9e8a1d ``src/magickit/core/ownership_records.py``).
C1_ISO_Z = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z")
T0 = datetime(2026, 12, 24, 9, 0, tzinfo=UTC)


def msg(msg_id: str, author: str, content: str) -> dict[str, Any]:
    return {"msg_id": msg_id, "author": author, "content": content}


def payload(*messages: dict[str, Any], status: str = "active") -> dict[str, Any]:
    return {"thread": {"status": status}, "messages": list(messages)}


def relay(pr: str, head: str | None, tail: str, msg_id: str = "msg-9") -> dict[str, Any]:
    body = "\n".join([render_relay_heading(pr, head), "", "VERDICT: APPROVE", "", tail])
    return msg(msg_id, RELAY_AUTHOR, body)


class Clock:
    def __init__(self, start: datetime = T0) -> None:
        self.now = start

    def __call__(self) -> datetime:
        self.now += timedelta(milliseconds=5)
        return self.now


class FakeMcp:
    def __init__(self, threads: dict[str, Any], *, total_delta: int = 0) -> None:
        # threads: "project/thread_id" -> payload (or an Exception to raise)
        self.threads = threads
        self.total_delta = total_delta
        self.fail_list: set[str] = set()
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        project = arguments["project"]
        if name == "chatroom_list_threads":
            if project in self.fail_list:
                raise MagickitMcpError("down")
            items = []
            for key, value in self.threads.items():
                p, t = key.split("/", 1)
                if p != project:
                    continue
                last = None
                if isinstance(value, dict) and value.get("messages"):
                    last = value["messages"][-1].get("msg_id")
                items.append({"thread_id": t, "last_msg_id": last or "msg-list"})
            return {"items": items, "total": len(items) + self.total_delta}
        value = self.threads[f"{project}/{arguments['thread_id']}"]
        if isinstance(value, Exception):
            raise value
        return value


def run_scan(mcp: FakeMcp, projects: list[str], roster: dict[str, Role] = ROSTER) -> ScanResult:
    return asyncio.run(scan(mcp, projects, lambda: roster, clock=Clock()))


# --- B2: one record per thread ------------------------------------------------------------------


def test_three_states_from_one_payload_each() -> None:
    at = iso_z(T0)
    ev = record_from_payload(
        "p", "T-a", payload(msg("msg-1", "Heisenberg", f"NEXT: pr-review {PR}")), ROSTER, at
    )
    none = record_from_payload("p", "T-b", payload(msg("msg-2", "Bohr", "STOP: done")), ROSTER, at)
    bad = record_from_payload(
        "p",
        "T-c",
        {"thread": {"status": "active"}, "messages": [{"msg_id": "msg-3", "content": 7}]},
        ROSTER,
        at,
    )
    assert ev.record is not None and ev.record.state is State.EVIDENCE
    assert ev.record.msg_id == "msg-1"
    assert ev.record.evidence == (
        {"pr": PR.casefold(), "route": "reviewing", "evidence_head": None},
    )
    assert none.record is not None and none.record.state is State.NONE
    assert (
        bad.record is not None and bad.record.state is State.UNREAD and bad.record.msg_id == "msg-3"
    )


def test_unread_without_a_tail_id_makes_no_record_and_is_incomplete() -> None:
    judged = record_from_payload("p", "T-c", {"thread": "x", "messages": []}, ROSTER, iso_z(T0))
    assert judged.record is None
    assert judged.incomplete == "unreadable_tail_id:p/T-c"


def test_key_is_the_judged_payload_tail_not_the_listing() -> None:
    mcp = FakeMcp({"p/T-a": payload(msg("msg-new", "Bohr", "NEXT: Heisenberg"))})
    real = mcp.call_tool

    async def stale_listing(name: str, arguments: dict[str, Any]) -> Any:
        out = await real(name, arguments)
        if name == "chatroom_list_threads":
            out["items"][0]["last_msg_id"] = "msg-old"
        return out

    mcp.call_tool = stale_listing  # type: ignore[method-assign]
    result = run_scan(mcp, ["p"])
    assert [r.msg_id for r in result.records] == ["msg-new"]


def test_transport_failure_makes_no_record() -> None:
    mcp = FakeMcp(
        {"p/T-a": MagickitMcpError("x"), "p/T-b": payload(msg("msg-1", "Bohr", "NEXT: Heisenberg"))}
    )
    result = run_scan(mcp, ["p"])
    assert [r.thread_id for r in result.records] == ["T-b"]
    assert not result.complete
    assert result.requests["chatroom_get_thread"].calls == 2  # the failed read is counted


def test_skipped_thread_is_none_from_the_listing_without_a_read() -> None:
    mcp = FakeMcp({"p/T-pr-review-1": payload(msg("msg-5", "Bohr", "x"))})
    result = run_scan(mcp, ["p"])
    assert [(r.thread_id, r.msg_id, r.state) for r in result.records] == [
        ("T-pr-review-1", "msg-5", State.NONE)
    ]
    assert [c[0] for c in mcp.calls] == ["chatroom_list_threads"]


# --- B1: the ruling is #704's, through the same functions -----------------------------------------

NONE_INPUTS = [
    msg("msg-1", "Bohr", f"BLOCKED-ON: pr {PR}\nNEXT: Einstein"),
    msg("msg-1", "Bohr", "STOP: done"),
    relay(OTHER, HEAD, "NEXT: Heisenberg", "msg-1"),
]
EVIDENCE_INPUTS = [
    msg("msg-1", "Heisenberg", f"NEXT: pr-review {PR}"),
    relay(PR, HEAD, "NEXT: Heisenberg", "msg-1"),
    relay(PR, HEAD, "NEXT: human", "msg-1"),
]


@pytest.mark.parametrize("latest", NONE_INPUTS + EVIDENCE_INPUTS)
def test_evidence_matches_collect(latest: dict[str, Any]) -> None:
    # Ask #704 about every PR the inputs name: a relay for another PR is that PR's evidence.
    answers = collect([PR, OTHER], [ThreadRead("p", "T-a", latest)], ROSTER)
    judged = record_from_payload("p", "T-a", payload(latest), ROSTER, iso_z(T0))
    assert judged.record is not None
    expected = [
        {"pr": a.pr.casefold(), "route": e.route.value, "evidence_head": e.evidence_head}
        for a in answers
        for e in a.evidence
    ]
    assert [dict(e) for e in judged.record.evidence] == expected
    assert judged.record.state is (State.EVIDENCE if expected else State.NONE)


def test_scan_goes_through_the_shared_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real_tail, real_read = pr_ownership.tail_evidence, pr_ownership.thread_read_from_payload

    def spy_tail(*a: Any, **k: Any) -> Any:
        seen.append("tail_evidence")
        return real_tail(*a, **k)

    def spy_read(*a: Any, **k: Any) -> Any:
        seen.append("thread_read_from_payload")
        return real_read(*a, **k)

    monkeypatch.setattr(ownership_push, "tail_evidence", spy_tail)
    monkeypatch.setattr(ownership_push, "thread_read_from_payload", spy_read)
    run_scan(FakeMcp({"p/T-a": payload(msg("msg-1", "Bohr", "NEXT: Heisenberg"))}), ["p"])
    assert seen == ["thread_read_from_payload", "tail_evidence"]
    assert ownership_push.__dict__["tail_evidence"] is spy_tail
    assert real_tail is pr_ownership.tail_evidence


def test_roster_change_changes_the_next_scan() -> None:
    threads = {"p/T-a": payload(relay(PR, HEAD, "NEXT: Feynman"))}
    before = run_scan(FakeMcp(threads), ["p"])
    after = run_scan(FakeMcp(threads), ["p"], {**ROSTER, "Feynman": Role.IMPLEMENTER})
    assert before.records[0].state is State.NONE
    assert after.records[0].state is State.EVIDENCE


# --- B3: completeness ---------------------------------------------------------------------------


def test_complete_scan_read_at_never_before_scan_started_at() -> None:
    result = run_scan(
        FakeMcp(
            {f"p/T-{i}": payload(msg(f"msg-{i}", "Bohr", "NEXT: Heisenberg")) for i in range(3)}
        ),
        ["p"],
    )
    assert result.complete
    started = result.scan_started_at
    assert C1_ISO_Z.fullmatch(started)
    for record in result.records:
        assert C1_ISO_Z.fullmatch(record.read_at)
        assert record.read_at >= started  # same width, so lexical order is time order


def test_listing_failure_is_incomplete() -> None:
    mcp = FakeMcp({"p/T-a": payload(msg("msg-1", "Bohr", "x"))})
    mcp.fail_list.add("p")
    result = run_scan(mcp, ["p"])
    assert result.incomplete == ["list_failed:p:MagickitMcpError"]
    assert result.requests["chatroom_list_threads"].calls == 1
    assert result.requests["chatroom_list_threads"].bytes == 0


def test_total_mismatch_is_incomplete() -> None:
    mcp = FakeMcp({"p/T-a": payload(msg("msg-1", "Bohr", "x"))}, total_delta=1)
    assert run_scan(mcp, ["p"]).incomplete == ["list_not_whole:p:1/2"]


def test_listing_at_the_limit_is_incomplete() -> None:
    threads = {f"p/T-{i}": payload(msg(f"msg-{i}", "Bohr", "x")) for i in range(LIST_LIMIT)}
    result = run_scan(FakeMcp(threads), ["p"])
    assert result.incomplete == [f"list_not_whole:p:{LIST_LIMIT}/{LIST_LIMIT}"]


def test_no_projects_is_incomplete() -> None:
    assert run_scan(FakeMcp({}), []).incomplete == ["no_projects"]


@pytest.mark.parametrize(
    ("count", "complete"), [(SNAPSHOT_MAX_RECORDS, True), (SNAPSHOT_MAX_RECORDS + 1, False)]
)
def test_snapshot_record_cap(count: int, complete: bool) -> None:
    per = 900
    threads: dict[str, dict[str, Any]] = {}
    for i in range(count):
        threads[f"p{i // per}/T-pr-review-{i}"] = payload(msg(f"msg-{i}", "Bohr", "x"))
    projects = sorted({k.split("/")[0] for k in threads})
    assert run_scan(FakeMcp(threads), projects).complete is complete


def test_request_counts_cover_every_input_kind() -> None:
    result = run_scan(
        FakeMcp(
            {
                "p/T-a": payload(msg("msg-1", "Bohr", "x")),
                "p/T-pr-review-1": payload(msg("msg-2", "B", "x")),
            }
        ),
        ["p"],
    )
    assert result.requests["chatroom_list_threads"].calls == 1
    assert result.requests["chatroom_get_thread"].calls == 1
    assert all(c.bytes > 0 for c in result.requests.values())


# --- sending -----------------------------------------------------------------------------------


class Recorder:
    def __init__(self, statuses: list[int | None]) -> None:
        self.statuses = statuses
        self.urls: list[str] = []

    def __call__(self, url: str, body: dict[str, Any]) -> PutResult:
        self.urls.append(url)
        return PutResult(self.statuses.pop(0) if self.statuses else 200)


def _records(n: int) -> list[OwnershipRecord]:
    return [OwnershipRecord("p", f"T-{i}", f"msg-{i}", State.NONE, iso_z(T0)) for i in range(n)]


def test_complete_scan_sends_one_snapshot_and_does_not_resend_on_409() -> None:
    result = ScanResult(iso_z(T0), ["p"], _records(3))
    put = Recorder([409])
    report = send(result, "http://m/", put)
    assert put.urls == ["http://m/v1/ownership/snapshot"]
    assert report.mode == "snapshot" and report.snapshot_status == 409


def test_incomplete_scan_sends_single_puts_and_stops_at_first_failure() -> None:
    result = ScanResult(iso_z(T0), ["p"], _records(4), incomplete=["read_failed:p/T-x:X"])
    put = Recorder([200, None, 200])
    report = send(result, "http://m", put)
    assert put.urls == ["http://m/v1/ownership/p/T-0/msg-0", "http://m/v1/ownership/p/T-1/msg-1"]
    assert report.mode == "records" and report.sent == 1 and report.stopped_after_failure


def test_kept_is_a_success() -> None:
    # C1 answers a not-newer record with 200 outcome=kept.
    result = ScanResult(iso_z(T0), ["p"], _records(2), incomplete=["x"])
    report = send(result, "http://m", Recorder([200, 200]))
    assert report.sent == 2 and not report.stopped_after_failure


# --- B6: the shared examples --------------------------------------------------------------------


def test_examples_have_the_shape_b_produces() -> None:
    data = json.loads(EXAMPLES.read_text(encoding="utf-8"))
    assert data["provenance"]["canonical_commit"] is None
    for example in data["examples"]:
        body = example["body"]
        record = OwnershipRecord(
            example["project"],
            example["thread_id"],
            example["msg_id"],
            State(body["state"]),
            body["read_at"],
            tuple(body["evidence"]),
        )
        assert record.body() == body
        assert C1_ISO_Z.fullmatch(body["read_at"])
        for row in body["evidence"]:
            assert set(row) == {"pr", "route", "evidence_head"}
            if row["route"] == "reviewing":
                assert row["evidence_head"] is None


def test_b_output_matches_the_reviewing_example() -> None:
    data = json.loads(EXAMPLES.read_text(encoding="utf-8"))
    example = next(e for e in data["examples"] if e["thread_id"] == "T-example-evidence")
    pr = example["body"]["evidence"][0]["pr"]
    judged = record_from_payload(
        example["project"],
        example["thread_id"],
        payload(msg(example["msg_id"], "Heisenberg", f"NEXT: pr-review {pr}")),
        ROSTER,
        example["body"]["read_at"],
    )
    assert judged.record is not None
    assert judged.record.snapshot_row() == {
        "project": example["project"],
        "thread_id": example["thread_id"],
        "msg_id": example["msg_id"],
        **example["body"],
    }


@pytest.mark.parametrize(
    ("thread_id", "make"),
    [
        (
            "T-example-confirmed",
            # The relay is written out independently of the fixture (PR-gate round 2
            # advisory 1): drifting the fixture's pr or evidence_head reds this test.
            lambda e: relay(
                "SpirrowGames/spirrow-magickit#213",
                "15bb74e27d04e17b077429713d39305186ea6197",
                "NEXT: Heisenberg",
                e["msg_id"],
            ),
        ),
        ("T-example-human", lambda e: msg(e["msg_id"], "Heisenberg", "done\nNEXT: human")),
        # PR-gate round 3 advisory 5: blocked and unread are generated too, not round-tripped.
        (
            "T-example-blocked",
            lambda e: msg(
                e["msg_id"],
                "Heisenberg",
                "waiting\nBLOCKED-ON: pr SpirrowGames/spirrow-mindwire#1\nNEXT: Bohr",
            ),
        ),
        # a tail whose content is not a string: #704 fails the read the same way every retry
        ("T-example-unread", lambda e: {"msg_id": e["msg_id"], "author": "Bohr", "content": None}),
    ],
)
def test_b_output_matches_the_generated_examples(thread_id: str, make: Any) -> None:
    """The confirmed and human examples are produced from a message, not copied (advisory 6)."""
    data = json.loads(EXAMPLES.read_text(encoding="utf-8"))
    example = next(e for e in data["examples"] if e["thread_id"] == thread_id)
    judged = record_from_payload(
        example["project"],
        example["thread_id"],
        payload(make(example)),
        ROSTER,
        example["body"]["read_at"],
    )
    assert judged.record is not None
    assert judged.record.snapshot_row() == {
        "project": example["project"],
        "thread_id": example["thread_id"],
        "msg_id": example["msg_id"],
        **example["body"],
    }


# --- B5: the routing pusher ---------------------------------------------------------------------


def test_routing_pusher_sends_only_for_scanned_projects() -> None:
    put = Recorder([])
    pusher = ownership_push.RoutingPusher(["p"], "http://m", put, clock=Clock())
    latest = msg("msg-1", "Heisenberg", f"NEXT: pr-review {PR}")
    assert pusher.push("p", "T-a", latest, ROSTER)
    assert not pusher.push("other", "T-a", latest, ROSTER)
    assert put.urls == ["http://m/v1/ownership/p/T-a/msg-1"]


def test_routing_pusher_stops_after_first_failure_a_new_pusher_resumes() -> None:
    put = Recorder([None, 200])
    pusher = ownership_push.RoutingPusher(["p"], "http://m", put, clock=Clock())
    latest = msg("msg-1", "Bohr", "NEXT: Heisenberg")
    assert not pusher.push("p", "T-a", latest, ROSTER)
    assert not pusher.push("p", "T-b", latest, ROSTER)
    assert len(put.urls) == 1
    # production builds one pusher per conductor run (loop_runner): the next run's pusher sends
    successor = ownership_push.RoutingPusher(["p"], "http://m", put, clock=Clock())
    assert successor.push("p", "T-b", latest, ROSTER)


def test_routing_pusher_never_raises() -> None:
    def boom(url: str, body: dict[str, Any]) -> PutResult:
        raise RuntimeError("down")

    pusher = ownership_push.RoutingPusher(["p"], "http://m", boom, clock=Clock())
    assert not pusher.push("p", "T-a", msg("msg-1", "Bohr", "x"), ROSTER)
    assert pusher.stopped


def test_routing_pusher_goes_through_the_shared_functions(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []
    real_tail, real_read = pr_ownership.tail_evidence, pr_ownership.thread_read_from_payload

    def spy_tail(*a: Any, **k: Any) -> Any:
        seen.append("tail_evidence")
        return real_tail(*a, **k)

    def spy_read(*a: Any, **k: Any) -> Any:
        seen.append("thread_read_from_payload")
        return real_read(*a, **k)

    monkeypatch.setattr(ownership_push, "tail_evidence", spy_tail)
    monkeypatch.setattr(ownership_push, "thread_read_from_payload", spy_read)
    pusher = ownership_push.RoutingPusher(["p"], "http://m", Recorder([]), clock=Clock())
    pusher.push("p", "T-a", msg("msg-1", "Bohr", "NEXT: Heisenberg"), ROSTER)
    assert seen == ["thread_read_from_payload", "tail_evidence"]


# --- CLI -----------------------------------------------------------------------------------------


def test_load_projects_reports_the_list_and_its_source(tmp_path: Path) -> None:
    cfg = tmp_path / "sweep.json"
    cfg.write_text(json.dumps({"clones": {"b": {}}, "projects": ["a"]}), encoding="utf-8")
    projects, source = ownership_push.load_projects(cfg)
    assert projects == ["a", "b"]
    assert source == f"sweep_projects({cfg})"


def test_run_without_dashboard_url_fails_fast(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse

    monkeypatch.delenv(ownership_push.DASHBOARD_URL_ENV, raising=False)
    # the dry run too: since B7 the project list is read from magickit
    for dry_run in (False, True):
        args = argparse.Namespace(dry_run=dry_run, url=None)
        assert ownership_push.run(args) == 2
        assert ownership_push.DASHBOARD_URL_ENV in capsys.readouterr().err


def test_measurement_has_m1_m2_m3() -> None:
    result = run_scan(FakeMcp({"p/T-a": payload(msg("msg-1", "Bohr", "x"))}), ["p"])
    out = ownership_push.measurement(result, 1.23456)
    assert out["m1_scan_seconds"] == 1.235
    assert out["m2_snapshot_bytes"] == len(ownership_push.encode_body(result.snapshot_body()))


def test_m2_is_the_size_the_putter_sends() -> None:
    import httpx

    result = run_scan(FakeMcp({"p/T-a": payload(msg("msg-1", "Bohr", "NEXT: Heisenberg"))}), ["p"])
    sent: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.content)
        return httpx.Response(200, json={"outcome": "stored"})

    put = ownership_push.http_putter(transport=httpx.MockTransport(handler))
    assert put("http://m/v1/ownership/snapshot", result.snapshot_body()).status == 200
    assert len(sent) == 1
    assert ownership_push.measurement(result, 0.0)["m2_snapshot_bytes"] == len(sent[0])
    assert json.loads(sent[0]) == result.snapshot_body()


def test_dry_run_cli_measures_and_writes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    import argparse
    from types import SimpleNamespace

    from spirrow_mindwire import config as config_mod
    from spirrow_mindwire.magickit import client as client_mod
    from spirrow_mindwire.magickit import read_only as read_only_mod

    fake = FakeMcp({"a/T-a": payload(msg("msg-1", "Bohr", "NEXT: Heisenberg"))})
    monkeypatch.setenv(ownership_push.DASHBOARD_URL_ENV, "http://dashboard")
    monkeypatch.setattr(client_mod, "StreamableHttpChatroomMcp", lambda url: fake)
    monkeypatch.setattr(read_only_mod, "ReadOnlyMcp", lambda inner, tools, label: inner)
    monkeypatch.setattr(
        config_mod,
        "load_settings",
        lambda: SimpleNamespace(conductor=SimpleNamespace(roster=ROSTER)),
    )

    def no_putter(**_: Any) -> Any:
        raise AssertionError("dry run must not build a putter")

    def no_send(*_: Any, **__: Any) -> Any:
        raise AssertionError("dry run must not send")

    monkeypatch.setattr(ownership_push, "http_putter", no_putter)
    monkeypatch.setattr(ownership_push, "send", no_send)
    body = {"projects": ["a"], "read_at": "2027-01-01T00:00:00Z"}
    monkeypatch.setattr(
        ownership_push, "http_getter", lambda **_: lambda url: ownership_push.GetResult(200, body)
    )
    args = argparse.Namespace(dry_run=True, url=None)
    assert ownership_push.run(args) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["dry_run"] is True
    assert "send" not in out
    assert out["records"] == 1
    assert out["m3_requests"]["chatroom_get_thread"]["calls"] == 1
    assert out["m2_snapshot_bytes"] > 0
    assert set(out["m3_requests"]) == {
        "chatroom_list_threads",
        "chatroom_get_thread",
        "ownership_projects",
    }


def test_conductor_push_ownership_sends_routed_head() -> None:
    """B5 wiring: the conductor hands the routed head (messages[-1]) of its own thread."""
    from types import SimpleNamespace

    from spirrow_mindwire.conductor.core import Conductor
    from spirrow_mindwire.value_objects import ThreadRef

    calls: list[tuple[Any, ...]] = []

    def push(*a: Any) -> bool:
        calls.append(a)
        return True

    pusher = SimpleNamespace(push=push)
    ref = ThreadRef(project_id="p", thread_id="T-x", chatroom_uri="u")
    head = msg("msg-2", "Bohr", "x\nNEXT: Heisenberg")
    fake = SimpleNamespace(_ownership_pusher=pusher, _thread_ref=ref, _roster=ROSTER)
    asyncio.run(Conductor._push_ownership(fake, [msg("msg-1", "Bohr", "a"), head]))  # type: ignore[arg-type]
    assert calls == [("p", "T-x", head, ROSTER)]
    calls.clear()
    asyncio.run(Conductor._push_ownership(fake, []))  # type: ignore[arg-type]
    none_set = SimpleNamespace(_ownership_pusher=None, _thread_ref=ref, _roster=ROSTER)
    asyncio.run(Conductor._push_ownership(none_set, [head]))  # type: ignore[arg-type]
    assert calls == []


def test_conductor_push_ownership_does_not_block_the_loop() -> None:
    """A delayed synchronous PUT runs off the event loop: another coroutine progresses meanwhile."""
    import threading
    from types import SimpleNamespace

    from spirrow_mindwire.conductor.core import Conductor
    from spirrow_mindwire.value_objects import ThreadRef

    release = threading.Event()

    def slow_push(*a: Any) -> bool:
        assert release.wait(5), "the other coroutine never ran while the PUT was pending"
        return True

    ref = ThreadRef(project_id="p", thread_id="T-x", chatroom_uri="u")
    fake = SimpleNamespace(
        _ownership_pusher=SimpleNamespace(push=slow_push), _thread_ref=ref, _roster=ROSTER
    )

    async def other() -> None:
        await asyncio.sleep(0.01)
        release.set()

    async def main() -> None:
        await asyncio.gather(
            Conductor._push_ownership(fake, [msg("msg-1", "Bohr", "a")]),  # type: ignore[arg-type]
            other(),
        )

    asyncio.run(main())
    assert release.is_set()


def test_routing_pusher_from_env_none_without_url_or_sweep(tmp_path: Path) -> None:
    sweep = tmp_path / "sweep.json"
    assert ownership_push.routing_pusher_from_env(sweep, {}) is None
    url = {ownership_push.DASHBOARD_URL_ENV: "http://m"}
    assert ownership_push.routing_pusher_from_env(sweep, url) is None  # missing file
    sweep.write_text(json.dumps({"projects": ["spirrow-mindwire"]}), encoding="utf-8")
    pusher = ownership_push.routing_pusher_from_env(sweep, url)
    assert pusher is not None
    assert pusher.projects == frozenset(["spirrow-mindwire"])


# --- round 3: listings that must not count as whole ---------------------------------------------


class _ListingMcp:
    def __init__(self, listing: dict[str, Any], threads: dict[str, Any]) -> None:
        self.listing = listing
        self.threads = threads
        self.reads: list[str] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        if name == "chatroom_list_threads":
            return self.listing
        self.reads.append(arguments["thread_id"])
        return self.threads[arguments["thread_id"]]


@pytest.mark.parametrize(
    ("items", "total"),
    [([], False), ([{"thread_id": "T-a", "last_msg_id": "msg-1"}], True)],
)
def test_boolean_total_is_not_a_count(items: list[dict[str, Any]], total: bool) -> None:
    mcp = _ListingMcp({"items": items, "total": total}, {"T-a": payload(msg("msg-1", "Bohr", "x"))})
    result = asyncio.run(scan(mcp, ["p"], lambda: ROSTER, clock=Clock()))
    assert not result.complete
    assert result.incomplete == [f"list_not_whole:p:{len(items)}/{total}"]
    assert result.records == []


def test_duplicate_listing_row_is_skipped_and_incomplete() -> None:
    row = {"thread_id": "T-a", "last_msg_id": "msg-1"}
    mcp = _ListingMcp(
        {"items": [row, dict(row)], "total": 2}, {"T-a": payload(msg("msg-1", "Bohr", "x"))}
    )
    result = asyncio.run(scan(mcp, ["p"], lambda: ROSTER, clock=Clock()))
    assert not result.complete
    assert result.incomplete == ["list_row_duplicate:p/T-a"]
    assert len(result.records) == 1
    assert mcp.reads == ["T-a"]


# --- B7: the project list comes from magickit's GET /v1/ownership/projects ------------------------

PROJECT_EXAMPLES = Path(__file__).parent / "data" / "ownership_records" / "projects_examples.json"


def _project_examples() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(PROJECT_EXAMPLES.read_text(encoding="utf-8"))
    return data


def test_projects_examples_are_canonical_here() -> None:
    data = _project_examples()
    assert data["provenance"]["canonical_commit"] is None
    assert data["valid"] and data["invalid"]


@pytest.mark.parametrize("example", _project_examples()["valid"], ids=lambda e: e["name"])
def test_projects_response_valid_examples(example: dict[str, Any]) -> None:
    response = ownership_push.GetResult(example["status"], example["body"])
    assert ownership_push.parse_projects_response(response) == example["projects"]


@pytest.mark.parametrize("example", _project_examples()["invalid"], ids=lambda e: e["name"])
def test_projects_response_failures(example: dict[str, Any]) -> None:
    response = ownership_push.GetResult(example["status"], example["body"])
    with pytest.raises(ownership_push.ProjectsUnavailableError):
        ownership_push.parse_projects_response(response)


def test_projects_response_rejects_any_bad_element() -> None:
    good = ["spirrow-mindwire", "spirrow-playproof"]
    body = {"projects": [*good, "bad project"], "read_at": "2027-01-01T00:00:00Z"}
    with pytest.raises(ownership_push.ProjectsUnavailableError, match="project_malformed"):
        ownership_push.parse_projects_response(ownership_push.GetResult(200, body))


def test_fetch_projects_reads_the_route_and_counts_the_request() -> None:
    import httpx

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200, json={"projects": ["spirrow-playproof"], "read_at": "2027-01-01T00:00:00Z"}
        )

    counts: dict[str, Any] = {}
    getter = ownership_push.http_getter(transport=httpx.MockTransport(handler))
    projects, source = ownership_push.fetch_projects("http://m/", getter, counts)
    assert seen == ["http://m/v1/ownership/projects"]
    assert projects == ["spirrow-playproof"]
    assert source == "magickit:/v1/ownership/projects"
    assert counts["ownership_projects"].calls == 1 and counts["ownership_projects"].bytes > 0


def test_http_getter_non_json_and_no_response() -> None:
    import httpx

    text = ownership_push.http_getter(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, text="<html>"))
    )("http://m/v1/ownership/projects")
    assert text.status == 200 and text.body is None
    with pytest.raises(ownership_push.ProjectsUnavailableError):
        ownership_push.parse_projects_response(text)

    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down", request=request)

    none = ownership_push.http_getter(transport=httpx.MockTransport(boom))("http://m/x")
    assert none.status is None


def test_authoritative_empty_project_list_is_a_complete_empty_scan() -> None:
    result = asyncio.run(
        scan(FakeMcp({}), [], lambda: ROSTER, clock=Clock(), empty_is_authoritative=True)
    )
    assert result.complete
    assert result.records == []
    assert result.snapshot_body()["records"] == []


def _cli_env(monkeypatch: pytest.MonkeyPatch, fake: Any, getter: Any) -> None:
    from types import SimpleNamespace

    from spirrow_mindwire import config as config_mod
    from spirrow_mindwire.magickit import client as client_mod
    from spirrow_mindwire.magickit import read_only as read_only_mod

    monkeypatch.setenv(ownership_push.DASHBOARD_URL_ENV, "http://dashboard")
    monkeypatch.setattr(client_mod, "StreamableHttpChatroomMcp", lambda url: fake)
    monkeypatch.setattr(read_only_mod, "ReadOnlyMcp", lambda inner, tools, label: inner)
    monkeypatch.setattr(
        config_mod,
        "load_settings",
        lambda: SimpleNamespace(conductor=SimpleNamespace(roster=ROSTER)),
    )
    monkeypatch.setattr(ownership_push, "http_getter", lambda **_: getter)


def test_scan_includes_projects_in_no_sweep_config(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """spirrow-playproof and spirrow-codepyxis are in none of the four production sweep.json
    files (msg-15066); the route lists them, so the scan covers them (msg-15200 Obj-6-2)."""
    import argparse

    fake = FakeMcp(
        {
            "spirrow-playproof/T-a": payload(msg("msg-1", "Bohr", "NEXT: Heisenberg")),
            "spirrow-codepyxis/T-b": payload(msg("msg-2", "Bohr", "NEXT: Heisenberg")),
        }
    )
    body = {
        "projects": ["spirrow-playproof", "spirrow-codepyxis"],
        "read_at": "2027-01-01T00:00:00Z",
    }
    _cli_env(monkeypatch, fake, lambda url: ownership_push.GetResult(200, body, "", 10))
    assert ownership_push.run(argparse.Namespace(dry_run=True, url=None)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["projects"] == ["spirrow-codepyxis", "spirrow-playproof"]
    assert out["projects_source"] == "magickit:/v1/ownership/projects"
    assert out["records"] == 2
    assert out["m3_requests"]["ownership_projects"] == {"calls": 1, "bytes": 10}


@pytest.mark.parametrize(
    "response",
    [
        ownership_push.GetResult(503, {"detail": "x"}),
        ownership_push.GetResult(None),
        ownership_push.GetResult(
            200, {"projects": ["a", "bad one"], "read_at": "2027-01-01T00:00:00Z"}
        ),
    ],
    ids=["503", "no-response", "one-bad-element"],
)
def test_failed_project_listing_sends_nothing_and_is_not_complete(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], response: Any
) -> None:
    import argparse

    class NoMcp:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            raise AssertionError("no scan after a failed project listing")

    def no_send(*_: Any, **__: Any) -> Any:
        raise AssertionError("no snapshot after a failed project listing")

    _cli_env(monkeypatch, NoMcp(), lambda url: response)
    monkeypatch.setattr(ownership_push, "send", no_send)
    assert ownership_push.run(argparse.Namespace(dry_run=False, url=None)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["complete"] is False
    assert out["records"] == 0
    assert "send" not in out
    assert out["incomplete"][0].startswith("projects_unavailable:")
    assert out["m3_requests"]["ownership_projects"]["calls"] == 1


def test_authoritative_empty_listing_sends_a_complete_empty_snapshot_live(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A 200 with ``[]`` through run() in live mode: one complete snapshot, zero records, no
    MCP reads (PR #804 gate round 1, Obj-3)."""
    import argparse

    class NoMcp:
        async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
            raise AssertionError("no MCP read for an empty project list")

    puts: list[tuple[str, dict[str, Any]]] = []

    def putter(url: str, body: dict[str, Any]) -> Any:
        puts.append((url, body))
        return ownership_push.PutResult(200, "")

    body = {"projects": [], "read_at": "2027-01-01T00:00:00Z"}
    _cli_env(monkeypatch, NoMcp(), lambda url: ownership_push.GetResult(200, body))
    monkeypatch.setattr(ownership_push, "http_putter", lambda **_: putter)
    assert ownership_push.run(argparse.Namespace(dry_run=False, url=None)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["complete"] is True
    assert out["records"] == 0
    assert len(puts) == 1
    url, sent = puts[0]
    assert url.endswith("/v1/ownership/snapshot")
    assert sent["records"] == []
