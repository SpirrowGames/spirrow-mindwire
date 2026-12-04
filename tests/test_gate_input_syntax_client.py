"""mindwire side of Lexora's parse API, against a fake Lexora (design v3.10-v3.12, msg-10445).

AC-11 (mindwire side): refusals and transport failures make every file of that request
``unparsed``. AC-12 (mindwire side), as two separate fixtures (msg-9806): capacity and splitting,
and parse success on valid syntax.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from spirrow_mindwire.naysayer.gate_input.syntax_client import (
    BODY_CAP_BYTES,
    MIB,
    PARSE_CAP_FILE_BYTES,
    PARSE_CAP_REQUEST_BYTES,
    PARSE_CAP_REQUEST_FILES,
    SYNTAX_UNITS_PATH,
    Anchor,
    FileStatus,
    ParseFile,
    SyntaxUnitsClient,
    UnitRange,
    plan_batches,
)

pytestmark = pytest.mark.anyio


class FakeLexora:
    """Implements the contract's shape. ``respond`` decides the answer per request."""

    def __init__(self, respond: Callable[[dict[str, Any]], httpx.Response] | None = None) -> None:
        self.requests: list[tuple[int, dict[str, Any]]] = []
        self._respond = respond or self.ok_empty

    @staticmethod
    def ok_empty(body: dict[str, Any]) -> httpx.Response:
        return httpx.Response(
            200,
            json={
                "files": [
                    {"path": f["path"], "blob_sha": f["blob_sha"], "status": "ok", "ranges": []}
                    for f in body["files"]
                ],
                "grammar_versions": {},
            },
        )

    def handler(self, request: httpx.Request) -> httpx.Response:
        assert request.url.path == SYNTAX_UNITS_PATH
        raw = request.content
        if len(raw) > BODY_CAP_BYTES:  # the server's last line of defence
            return httpx.Response(413)
        body = json.loads(raw)
        self.requests.append((len(raw), body))
        return self._respond(body)

    def client(self) -> SyntaxUnitsClient:
        return SyntaxUnitsClient("http://lexora.test", transport=httpx.MockTransport(self.handler))


def _file(path: str, content: str, anchors: tuple[Anchor, ...] = (Anchor(1, 1),)) -> ParseFile:
    return ParseFile(path=path, blob_sha=f"sha-{path}", content=content, anchors=anchors)


async def _units(fake: FakeLexora, files: list[ParseFile]) -> dict[str, Any]:
    client = fake.client()
    try:
        return await client.units(files, repo="o/r", head_sha="h" * 40)
    finally:
        await client.aclose()


# ---- AC-12, fixture 1: capacity and splitting (no parse success required) ----


async def test_capacity_every_file_sent_once_within_both_limits() -> None:
    files = [
        # ~1 MiB of control characters: about 6 MiB once JSON-escaped.
        _file("ctrl.bin.py", "\x01" * (PARSE_CAP_FILE_BYTES - 1)),
        *[_file(f"big{i}.py", "x = 1\n" * (170_000)) for i in range(9)],  # ~1 MiB each
        *[_file(f"s{i}.py", "pass\n") for i in range(250)],
    ]
    fake = FakeLexora()
    answers = await _units(fake, files)

    sent = [f["path"] for _, body in fake.requests for f in body["files"]]
    assert sorted(sent) == sorted(f.path for f in files)  # none missing, none duplicated
    assert len(fake.requests) >= 2
    for size, body in fake.requests:
        assert size <= BODY_CAP_BYTES
        assert sum(len(f["content"].encode()) for f in body["files"]) <= PARSE_CAP_REQUEST_BYTES
        assert len(body["files"]) <= PARSE_CAP_REQUEST_FILES
    assert set(answers) == {f.path for f in files}
    assert not any(
        u.reason in ("http-413", "over-body-cap", "over-parse-cap") for u in answers.values()
    )


async def test_content_under_8mib_but_body_over_12mib_is_split_and_all_succeed() -> None:
    files = [_file(f"c{i}.txt", "\x00" * (700 * 1024)) for i in range(4)]  # 2.8 MiB content
    batches, local = plan_batches(files, repo="o/r", head_sha="h")
    assert local == []
    assert sum(b.content_bytes for b in batches) < PARSE_CAP_REQUEST_BYTES
    assert sum(len(b.body) for b in batches) > BODY_CAP_BYTES  # one request would be refused
    fake = FakeLexora()
    answers = await _units(fake, files)
    assert len(fake.requests) >= 2
    assert all(u.status is FileStatus.OK for u in answers.values())


def test_file_count_cap_splits() -> None:
    files = [_file(f"f{i}.py", "pass\n") for i in range(PARSE_CAP_REQUEST_FILES + 1)]
    batches, _ = plan_batches(files, repo="o/r", head_sha="h")
    assert [len(b.files) for b in batches] == [PARSE_CAP_REQUEST_FILES, 1]


def test_measured_bytes_are_the_sent_bytes() -> None:
    files = [_file("a.py", 'é\x00"\\\n' * 1000), _file("b.py", "🙂\n")]
    batches, _ = plan_batches(files, repo="o/r", head_sha="h")
    (batch,) = batches
    assert json.loads(batch.body)["files"][0]["content"] == files[0].content
    assert len(batch.body) <= BODY_CAP_BYTES


async def test_file_over_1mib_is_unparsed_without_being_sent() -> None:
    files = [_file("huge.py", "a" * (MIB + 1)), _file("ok.py", "pass\n")]
    fake = FakeLexora()
    answers = await _units(fake, files)
    sent = [f["path"] for _, body in fake.requests for f in body["files"]]
    assert sent == ["ok.py"]
    assert answers["huge.py"].status is FileStatus.UNPARSED
    assert answers["huge.py"].reason == "over-parse-cap"


# ---- AC-12, fixture 2: parse success on valid syntax ----


async def test_parse_success_on_valid_python() -> None:
    src = "def f():\n    return 1\n\n\ndef g():\n    return 2\n"

    def respond(body: dict[str, Any]) -> httpx.Response:
        (f,) = body["files"]
        assert f["content"] == src
        assert f["anchors"] == [{"start": 2, "end": 2}, {"gap_after": 4}]
        return httpx.Response(
            200,
            json={
                "files": [
                    {
                        "path": f["path"],
                        "blob_sha": f["blob_sha"],
                        "status": "ok",
                        "ranges": [{"start": 1, "end": 2, "heading": "def f():"}],
                    }
                ],
                "grammar_versions": {"python": "0.23.6"},
            },
        )

    files = [_file("m.py", src, (Anchor(2, 2), Anchor(gap_after=4)))]
    answers = await _units(FakeLexora(respond), files)
    assert answers["m.py"].status is FileStatus.OK
    assert answers["m.py"].ranges == (UnitRange(1, 2, "def f():"),)


# ---- AC-11 (mindwire side) and the other refusal paths: every file -> unparsed ----


def _raise(exc: Exception) -> Callable[[dict[str, Any]], httpx.Response]:
    def respond(body: dict[str, Any]) -> httpx.Response:
        raise exc

    return respond


@pytest.mark.parametrize(
    ("respond", "reason"),
    [
        (lambda b: httpx.Response(503, json={"detail": "queue full"}), "http-503"),
        (lambda b: httpx.Response(413), "http-413"),
        (lambda b: httpx.Response(500), "http-500"),
        (_raise(httpx.ReadTimeout("deadline")), "timeout"),
        (_raise(httpx.RemoteProtocolError("peer closed")), "connection: RemoteProtocolError"),
        (_raise(httpx.ConnectError("refused")), "connection: ConnectError"),
        (lambda b: httpx.Response(200, content=b"not json"), "malformed-json"),
        (lambda b: httpx.Response(200, json=[]), "bad-shape"),
    ],
    ids=["503", "413", "500", "timeout", "dropped", "connect", "malformed", "shape"],
)
async def test_refusals_make_every_file_unparsed(
    respond: Callable[[dict[str, Any]], httpx.Response], reason: str
) -> None:
    files = [_file("a.py", "pass\n"), _file("b.py", "pass\n"), _file("c.md", "# t\n")]
    answers = await _units(FakeLexora(respond), files)
    assert set(answers) == {"a.py", "b.py", "c.md"}  # none missing
    for u in answers.values():
        assert u.status is FileStatus.UNPARSED
        assert u.reason == reason
        assert u.ranges == ()


async def test_server_side_413_is_unparsed_for_that_request_only() -> None:
    # The real 413 path: a server with a smaller body limit than ours refuses the first batch.
    big = [_file(f"z{i}.txt", "\x00" * (700 * 1024)) for i in range(4)]

    class Strict(FakeLexora):
        def handler(self, request: httpx.Request) -> httpx.Response:
            if len(request.content) > 5 * MIB:
                return httpx.Response(413)
            return super().handler(request)

    answers = await _units(Strict(), big)
    statuses = {u.status for u in answers.values()}
    assert len(answers) == 4
    assert FileStatus.UNPARSED in statuses
    assert all(u.reason == "http-413" for u in answers.values() if u.status is FileStatus.UNPARSED)


@pytest.mark.parametrize(
    ("entry", "reason"),
    [
        (None, "missing-from-response"),
        ({"blob_sha": "other", "status": "ok", "ranges": []}, "blob-sha-mismatch"),
        ({"status": "ok", "ranges": [{"start": 1, "end": 9}]}, "bad-ranges"),
        (
            {"status": "ok", "ranges": [{"start": 2, "end": 2}, {"start": 1, "end": 1}]},
            "bad-ranges",
        ),
        ({"status": "weird", "ranges": []}, "bad-status"),
        ({"status": "no_grammar"}, "server-no_grammar"),
        ({"status": "unparsed"}, "server-unparsed"),
    ],
)
async def test_per_file_faults(entry: dict[str, Any] | None, reason: str) -> None:
    def respond(body: dict[str, Any]) -> httpx.Response:
        files = []
        for f in body["files"]:
            if f["path"] == "bad.py":
                if entry is None:
                    continue
                files.append({"path": "bad.py", "blob_sha": f["blob_sha"], **entry})
            else:
                files.append(
                    {"path": f["path"], "blob_sha": f["blob_sha"], "status": "ok", "ranges": []}
                )
        return httpx.Response(200, json={"files": files})

    files = [_file("bad.py", "a\nb\nc\n"), _file("good.py", "pass\n")]
    answers = await _units(FakeLexora(respond), files)
    assert answers["good.py"].status is FileStatus.OK
    assert answers["bad.py"].status is not FileStatus.OK
    assert answers["bad.py"].reason == reason


def test_line_count_splits_on_newline_only() -> None:
    assert _file("a", "a\x0bb" + chr(0x2028) + "c\n").line_count == 1
    assert _file("a", "a\nb").line_count == 2
    assert _file("a", "").line_count == 0
