"""Tests for :mod:`spirrow_mindwire.naysayer.attach` (PR-3 prime offline trial, msg-13977 v2)."""

from __future__ import annotations

import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest

from spirrow_mindwire.lexora.client import ChatMessage
from spirrow_mindwire.magickit import readonly_redact
from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer.adr_index import AdrEntry
from spirrow_mindwire.naysayer.gate_input.capacity import flatten_for_lexora
from spirrow_mindwire.naysayer.repo_read import ReceivedRanges, RepoReader, RepoSource


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        check=True,
    )
    return out.stdout.decode().strip()


@pytest.fixture
def reader(tmp_path: Path) -> RepoReader:
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "core.autocrlf", "false")
    (r / "src").mkdir()
    (r / "src" / "a.py").write_bytes("".join(f"line {i}\n" for i in range(1, 101)).encode())
    (r / "src" / "b.py").write_bytes(b"x = 1\ncall_me()\ny = 2\n")
    (r / "src" / "sec.py").write_bytes(b"token = 'ghp_" + b"A" * 36 + b"'\n")
    (r / "docs").mkdir()
    (r / "docs" / "adr.md").write_bytes(b"# ADR\nbody\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "init")
    return RepoReader([RepoSource("head", r / ".git", _git(r, "rev-parse", "HEAD"))])


def _render(prefix: str) -> at.Renderer:
    def render(
        atts: Sequence[at.Attachment], missing: Sequence[at.NotAttached]
    ) -> list[ChatMessage]:
        return [
            ChatMessage("system", "sys"),
            ChatMessage("user", prefix + "\n" + at.render_attachment_block(atts, missing)),
        ]

    return render


def _span(path: str, s: int, e: int, p: at.Priority) -> at.SpanRequest:
    return at.SpanRequest("head", path, s, e, p)


def test_gather_labels_and_records_nothing(reader: RepoReader) -> None:
    got = at.gather_spans(reader, [_span("src/a.py", 3, 5, at.Priority.CHANGED_UNIT)])
    (a,) = got.attachments
    assert (a.path, a.start, a.end) == ("src/a.py", 3, 5)
    assert a.text.splitlines() == ["3: line 3", "4: line 4", "5: line 5"]
    assert a.source_label.startswith("head@") and "state under review" in a.header()
    assert reader.received.paths() == []


def test_unreadable_span_is_listed(reader: RepoReader) -> None:
    got = at.gather_spans(reader, [_span("nope.py", 1, 2, at.Priority.CALLER)])
    assert got.attachments == [] and got.not_attached[0].reason == "unreadable"


def test_redaction_applied_and_fail_closed(
    reader: RepoReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    got = at.gather_spans(reader, [_span("src/sec.py", 1, 1, at.Priority.CALLER)])
    assert "ghp_" not in got.attachments[0].text

    def boom(_v: object) -> object:
        raise readonly_redact.RedactionError("x")

    monkeypatch.setattr(at, "redact_result", boom)
    got = at.gather_spans(reader, [_span("src/a.py", 1, 1, at.Priority.CALLER)])
    assert got.attachments == [] and got.not_attached[0].reason == "redaction_failed"


def test_fit_drops_lowest_priority_first_and_measures_whole_prompt(reader: RepoReader) -> None:
    got = at.gather_spans(
        reader,
        [
            _span("src/a.py", 1, 40, at.Priority.REQUESTED),
            _span("src/a.py", 41, 80, at.Priority.ADR),
            _span("src/a.py", 81, 100, at.Priority.CALLER),
        ],
    )
    base = len(flatten_for_lexora(_render("p")([got.attachments[0]], [])))
    received = ReceivedRanges()
    res = at.fit_prompt(_render("p"), got, received=received, limit=base + 200)
    assert res.comparable
    assert [a.priority for a in res.attachments] == [at.Priority.REQUESTED]
    dropped = [n for n in res.not_attached if n.reason == "over_limit"]
    assert [n.what for n in dropped] == ["head:src/a.py L41-L80", "head:src/a.py L81-L100"]
    assert res.chars == len(flatten_for_lexora(res.messages)) <= base + 200
    assert received.covers("head", "src/a.py", 1, 40)
    assert not received.covers("head", "src/a.py", 41, 41)


def test_not_comparable_when_over_without_attachments(reader: RepoReader) -> None:
    got = at.gather_spans(reader, [_span("src/a.py", 1, 5, at.Priority.CALLER)])
    received = ReceivedRanges()
    res = at.fit_prompt(_render("x" * 500), got, received=received, limit=100)
    assert not res.comparable and res.attachments == ()
    assert received.paths() == []


def test_caller_spans_and_truncation_note(
    reader: RepoReader, monkeypatch: pytest.MonkeyPatch
) -> None:
    spans, note = at.caller_spans(reader, "head", "call_me()")
    assert note is None and [(s.path, s.start, s.end) for s in spans] == [("src/b.py", 1, 22)]
    assert reader.received.paths() == []
    monkeypatch.setattr(at, "GREP_MAX_HITS", 0)
    _spans, note = at.caller_spans(reader, "head", "line")
    assert note is not None and "only the first 0" in note


def test_extract_references() -> None:
    refs = at.extract_references(
        ["see `repo_read.py` L48 and src/x/capacity.py:114, ADR-2026-05-31-15 at 9ab3f18"]
    )
    assert ("src/x/capacity.py", 114, 114) in refs.path_lines
    assert refs.adr_ids == ("ADR-2026-05-31-15",)
    assert refs.commits == ("9ab3f18",)


def test_adr_spans_repo_only() -> None:
    entries = [
        AdrEntry("ADR-A", "t", None, "repo:docs/adr.md"),
        AdrEntry("ADR-B", "t", None, "chatroom:p/T#msg-1"),
    ]
    spans, missing = at.adr_spans(entries, ["ADR-A", "ADR-B", "ADR-C"], "head")
    assert [s.path for s in spans] == ["docs/adr.md"]
    assert [m.reason for m in missing] == ["chatroom_locator", "unreadable"]


def test_parse_read_requests() -> None:
    assert at.parse_read_requests("verdict only") is None
    reply = (
        "text\n<!-- mindwire:read-request v1 -->\n"
        '[{"op":"read","source":"head","path":"a","start":1,"end":2},'
        '{"op":"grep","source":"head","pattern":"f"},{"op":"list"}]\n'
    )
    got = at.parse_read_requests(reply)
    assert got is not None and [r["op"] for r in got] == ["read", "grep", "invalid"]
    assert at.parse_read_requests("<!-- mindwire:read-request v1 -->\nnot json") == [
        {"op": "invalid"}
    ]


def test_reversed_span_is_unreadable_and_not_recorded(reader: RepoReader) -> None:
    got = at.gather_spans(reader, [_span("src/a.py", 8, 3, at.Priority.CALLER)])
    assert got.attachments == [] and got.not_attached[0].reason == "unreadable"


def test_parse_read_requests_raw_decode_shapes() -> None:
    m = at.READ_REQUEST_MARKER
    arr = '[{"op":"list","source":"head","path":""}]'
    for reply in (f"{m}\n{arr}\nVERDICT: x", f"{m}\n```json\n{arr}\n```\nmore"):
        got = at.parse_read_requests(reply)
        assert got is not None and [r["op"] for r in got] == ["list"]
    # Prose between the marker and an unrelated array: invalid, the array is not counted.
    assert at.parse_read_requests(f"{m}\noops prose\n{arr}") == [{"op": "invalid"}]


def test_metadata_redaction_fails_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    secret = "ghp_" + "A" * 36
    att = at.Attachment(
        "head",
        "head",
        f"src/{secret}.py",
        1,
        1,
        "1: x",
        at.Priority.CALLER,
        "review_state",
        (f"note {secret}",),
    )
    miss = at.NotAttached(f"head:{secret}.py L1-L2", "unreadable")
    block = at.render_attachment_block([att], [miss])
    assert secret not in block

    def boom(_v: object) -> object:
        raise readonly_redact.RedactionError("x")

    monkeypatch.setattr(at, "redact_result", boom)
    block = at.render_attachment_block([att], [miss])
    assert secret not in block
    assert "attachment #1 (metadata redaction failed)" in block
    assert "item #1: not attached (unreadable; description redaction failed)" in block
