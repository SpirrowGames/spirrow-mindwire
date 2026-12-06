"""Tests for :mod:`spirrow_mindwire.naysayer.repo_read_verify`.

Thread T-naysayer-reads-the-repo-read-only, PR-2.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.github.client import ReviewEvent
from spirrow_mindwire.naysayer import repo_read_verify as rv
from spirrow_mindwire.naysayer.pr_review import (
    Objection,
    ObjectionParse,
    ObjectionReport,
    derive_verdict,
    parse_objections,
)
from spirrow_mindwire.naysayer.repo_read import ReceivedRanges, RepoReader, RepoSource
from spirrow_mindwire.naysayer.repo_read_verify import (
    DiffBaseline,
    EvidenceItem,
    ReviewFailedError,
    check_evidence,
    derive_verdict_disposed,
    diff_baseline,
    dispose,
    read_fields,
)
from spirrow_mindwire.naysayer.review_rounds import read_objection_block

DIFF = """\
diff --git a/src/a.py b/src/a.py
--- a/src/a.py
+++ b/src/a.py
@@ -1,4 +1,4 @@
 def f():
-    init()
+    x = 1
     return 2
 # tail
"""

HEAD_A = "def f():\n    x = 1\n    return 2\n# tail\nold_unrelated()\n"


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        check=True,
    )
    return out.stdout.decode().strip()


@pytest.fixture
def env(tmp_path: Path) -> tuple[RepoReader, DiffBaseline, ReceivedRanges, str]:
    r = tmp_path / "r"
    (r / "src").mkdir(parents=True)
    _git(r, "init", "-q")
    _git(r, "config", "core.autocrlf", "false")
    (r / "src" / "a.py").write_bytes(HEAD_A.encode())
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "head")
    sha = _git(r, "rev-parse", "HEAD")
    received = ReceivedRanges()
    reader = RepoReader([RepoSource("head", r / ".git", sha)], received=received)
    baseline = diff_baseline(DIFF)
    baseline.record_into(received)
    return reader, baseline, received, sha


def _ev(source: str, start: int, end: int, quote: str, path: str = "src/a.py") -> EvidenceItem:
    return EvidenceItem(source, path, start, end, quote)


def _element(cls: str, evidence: list[dict[str, Any]], **extra: object) -> dict[str, Any]:
    return {"class": cls, "where": "src/a.py:2", "evidence": evidence, **extra}


def _report(elements: list[dict[str, Any]]) -> tuple[ObjectionReport, tuple[object, ...]]:
    body = f"<!-- mindwire:objections v1 -->\n{json.dumps(elements)}\nVERDICT: REQUEST_CHANGES\n"
    report = parse_objections(body)
    block = read_objection_block(body)
    assert block.elements is not None
    return report, block.elements


def test_diff_baseline_sides() -> None:
    b = diff_baseline(DIFF)
    assert b.head_changed == {"src/a.py": {2}}
    assert b.head_hunks == {"src/a.py": [(1, 4)]}
    assert b.base_lines == {"src/a.py": {2: "    init()"}}


def test_evidence_verdicts(env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str]) -> None:
    reader, baseline, received, sha = env

    def chk(item: EvidenceItem) -> str:
        return check_evidence(item, reader=reader, baseline=baseline, received=received)

    assert chk(_ev("head", 2, 2, "x  =  1")) == "ok"  # whitespace normalised
    assert chk(_ev(f"head@{sha}", 2, 3, "x = 1 return 2")) == "ok"
    assert chk(_ev("head@" + "0" * 40, 2, 2, "x = 1")) == "not_found"
    assert chk(_ev("ref:ue@" + "0" * 40, 2, 2, "x = 1")) == "not_found"
    assert chk(_ev("head", 2, 2, "x", path="nope.py")) == "not_found"
    assert chk(_ev("head", 9, 9, "x")) == "not_found"
    assert chk(_ev("head", 2, 2, "y = 1")) == "quote_mismatch"
    assert chk(_ev("head", 2, 2, "")) == "quote_mismatch"
    # Line 5 exists and the quote is right, but the naysayer never received it.
    assert chk(_ev("head", 5, 5, "old_unrelated()")) == "not_received"
    assert reader.read_file("head", "src/a.py", 5, 5)
    assert chk(_ev("head", 5, 5, "old_unrelated()")) == "ok"


def test_driver_reads_are_not_received(
    env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str],
) -> None:
    reader, _, received, _ = env
    assert reader.pinned_lines("head", "src/a.py") == HEAD_A.splitlines()
    assert not received.covers("head", "src/a.py", 5, 5)


def test_base_evidence_is_diff_removed_side(
    env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str],
) -> None:
    reader, baseline, received, _ = env

    def chk(item: EvidenceItem) -> str:
        return check_evidence(item, reader=reader, baseline=baseline, received=received)

    assert chk(_ev("base", 2, 2, "init()")) == "ok"
    assert chk(_ev("base", 2, 2, "nope")) == "quote_mismatch"
    assert chk(_ev("base", 1, 2, "def f(): init()")) == "not_received"


def test_read_fields_and_malformed() -> None:
    f = read_fields(
        {
            "evidence": [
                {"source": "head", "path": "p", "line_start": 3, "quote": "q"},
                "junk",
                {"source": "head", "path": "p", "line_start": True},
            ],
            "preexisting": {"path": "p", "symbol": "C"},
            "reopens": {"ledger_id": "Obj-1-2", "new_fact_evidence": []},
            "late_reason": "r",
            "impact_scan": [{"symbol": "f", "callers_checked": "g", "result": "ok"}],
        }
    )
    assert f.evidence == (EvidenceItem("head", "p", 3, 3, "q"),)
    assert f.malformed_evidence == 2
    assert f.preexisting is not None and f.preexisting.symbol == "C"
    assert f.reopens is not None and f.reopens.ledger_id == "Obj-1-2"
    assert f.late_reason == "r" and len(f.impact_scan) == 1
    assert read_fields("x") == rv.RepoReadFields()


def _ok(start: int = 2, quote: str = "x = 1") -> dict[str, Any]:
    return {
        "source": "head",
        "path": "src/a.py",
        "line_start": start,
        "line_end": start,
        "quote": quote,
    }


def test_disposition_order(env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str]) -> None:
    reader, baseline, received, _ = env
    elements = [
        _element("correctness", [_ok()]),
        _element("correctness", [_ok(), _ok(quote="wrong")]),
        _element("correctness", [_ok(quote="wrong")]),
        _element("correctness", [_ok(1, "def f():")]),  # received, but not a changed line
        _element("correctness", [_ok()], preexisting={"path": "src/a.py", "symbol": "f"}),
        _element("structure", [_ok()]),
        _element(
            "correctness",
            [
                {
                    "source": "base",
                    "path": "src/a.py",
                    "line_start": 2,
                    "line_end": 2,
                    "quote": "init()",
                }
            ],
        ),
    ]
    report, raw = _report(elements)
    d = dispose(report, raw, reader=reader, baseline=baseline, received=received)
    got = [(i.disposition, i.reason) for i in d.items]
    assert got == [
        ("blocking", "evidence_ok"),
        ("blocking", "evidence_partial"),
        ("advisory", "evidence_unverified"),
        ("needs_review", "not_in_change"),
        ("advisory", "preexisting"),
        ("advisory", "class_advisory"),
        ("blocking", "evidence_ok"),
    ]
    assert [i.evidence_ok for i in d.items[:2]] == [1, 1]
    assert d.items[1].evidence_total == 2
    assert "根拠 1/2 確認" in rv.render_evidence_status(d.items[1])
    assert "quote_mismatch" in rv.render_evidence_status(d.items[1])
    assert len(d.preexisting) == 1
    assert derive_verdict_disposed(d) is ReviewEvent.REQUEST_CHANGES


def test_needs_review_alone_blocks(
    env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str],
) -> None:
    reader, baseline, received, _ = env
    report, raw = _report([_element("correctness", [_ok(1, "def f():")])])
    d = dispose(report, raw, reader=reader, baseline=baseline, received=received)
    assert derive_verdict_disposed(d) is ReviewEvent.REQUEST_CHANGES


def test_unverified_correctness_alone_approves(
    env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str],
) -> None:
    reader, baseline, received, _ = env
    report, raw = _report([_element("correctness", [_ok(quote="not there")])])
    assert derive_verdict(report) is ReviewEvent.REQUEST_CHANGES  # the class alone would block
    d = dispose(report, raw, reader=reader, baseline=baseline, received=received)
    assert d.items[0].disposition == "advisory"
    assert derive_verdict_disposed(d) is ReviewEvent.APPROVE


def test_missing_report_stays_request_changes(
    env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str],
) -> None:
    reader, baseline, received, _ = env
    report = parse_objections("no block at all")
    assert report.status is ObjectionParse.MISSING
    d = dispose(report, (), reader=reader, baseline=baseline, received=received)
    assert derive_verdict_disposed(d) is ReviewEvent.REQUEST_CHANGES


def test_check_exception_is_review_failed(
    env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    reader, baseline, received, _ = env
    report, raw = _report([_element("correctness", [_ok()])])

    class Failed:
        returncode = 128
        stdout = b""

    monkeypatch.setitem(reader._runners, "head", lambda args: Failed())
    called: list[object] = []
    monkeypatch.setattr(rv, "derive_verdict_disposed", lambda r: called.append(r))
    with pytest.raises(ReviewFailedError):
        dispose(report, raw, reader=reader, baseline=baseline, received=received)
    assert called == []
    with pytest.raises(ReviewFailedError):
        dispose(report, raw[:0], reader=reader, baseline=baseline, received=received)


def test_ledger_counts_only(env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str]) -> None:
    reader, baseline, received, _ = env
    report, raw = _report(
        [
            _element("correctness", [_ok()]),
            _element("correctness", [_ok()], reopens={"ledger_id": "L1", "new_fact_evidence": []}),
            _element("correctness", [_ok()]),
        ]
    )
    seen = iter(["L1", "L1", None])

    def ledger(o: Objection, f: rv.RepoReadFields) -> str | None:
        return next(seen)

    d = dispose(report, raw, reader=reader, baseline=baseline, received=received, ledger=ledger)
    assert d.ledger_connected and d.ledger_matches == 2 and d.ledger_reopen_missing == 1
    assert all(i.disposition == "blocking" for i in d.items)  # recorded, never decided
    plain = dispose(report, raw, reader=reader, baseline=baseline, received=received)
    assert not plain.ledger_connected and plain.ledger_matches == 0


def test_read_list_is_from_record(
    env: tuple[RepoReader, DiffBaseline, ReceivedRanges, str],
) -> None:
    _, _, received, _ = env
    text = rv.render_read_list(received)
    assert "- base:src/a.py" in text and "- head:src/a.py" in text
    assert "(none)" in rv.render_read_list(ReceivedRanges())


def test_rules_file_loads_under_limit() -> None:
    text, version = rv.load_repo_read_rules()
    assert version == 1
    assert len(text.encode()) < rv.RULES_MAX_BYTES
    for n in range(1, 15):
        assert f"\n{n}. " in text
    assert not any(line.startswith(("VERDICT", "<!-- mindwire:")) for line in text.splitlines())


@pytest.mark.parametrize(
    "content",
    [
        "no frontmatter\n",
        "---\nversion: 2\n---\nx\n",
        "---\nversion: true\n---\n",
        "---\nversion: 1\n",
    ],
)
def test_rules_loader_refuses(tmp_path: Path, content: str) -> None:
    p = tmp_path / "rules.md"
    p.write_text(content, encoding="utf-8")
    with pytest.raises(rv.RepoReadRulesError):
        rv.load_repo_read_rules(p)
    big = tmp_path / "big.md"
    big.write_text("---\nversion: 1\n---\n" + "x" * 8000, encoding="utf-8")
    with pytest.raises(rv.RepoReadRulesError):
        rv.load_repo_read_rules(big)


def test_repo_read_preamble_appends_after_sot() -> None:
    from spirrow_mindwire.naysayer.principles import build_preamble

    sot = build_preamble()
    text, _ = rv.load_repo_read_rules()
    full = rv.build_repo_read_preamble()
    assert full.startswith(sot)
    assert full.endswith(text)
    assert "repo_read_rules_version=1" in full


_HDR = "diff --git a/src/a.py b/src/a.py\n--- a/src/a.py\n+++ b/src/a.py\n"


@pytest.mark.parametrize(
    "body",
    [
        "@@ -1,4 +1,4 @@\n",  # truncated right after the header: no row delivered
        "@@ -1,4 +1,4 @@",  # same, without a final LF
        "@@ -1,4 +1,4 @@\n def f():\n-    init()\n",  # truncated mid-hunk
        "@@ -1,0 +1,1 @@\n-gone\n",  # removed row with an old count of zero (underflow)
        "@@ -1,1 +1,0 @@\n+new\n",  # added row with a new count of zero (underflow)
        "@@ -1,1 +1,1 @@\n-a\n+b\n+extra\n",  # overfull: one row more than declared
        "@@ -1,1 +1,1 @@\n-a\n+b\n context\n",  # overfull by a context row
    ],
)
def test_diff_baseline_rejects_malformed_hunks(body: str) -> None:
    with pytest.raises(ValueError):
        diff_baseline(_HDR + body)


def test_diff_baseline_accepts_exact_hunks() -> None:
    two = (
        _HDR
        + "@@ -1,1 +1,1 @@\n-a\n+b\n\\ No newline at end of file\n"
        + "diff --git a/src/b.py b/src/b.py\n--- a/src/b.py\n+++ b/src/b.py\n"
        + "@@ -3,2 +3,3 @@\n x\n+y\n z\n"
    )
    b = diff_baseline(two)
    assert b.head_hunks == {"src/a.py": [(1, 1)], "src/b.py": [(3, 5)]}
    assert b.head_changed == {"src/a.py": {1}, "src/b.py": {4}}
    assert b.base_lines == {"src/a.py": {1: "a"}}
    assert diff_baseline(DIFF.rstrip("\n")).head_hunks == {"src/a.py": [(1, 4)]}


def test_header_path_decodes_quoted_spellings() -> None:
    assert rv._header_path('"b/src/\\tname.py"') == "src/\tname.py"
    assert rv._header_path('"a/src/\\346\\227\\245.py"') == "src/日.py"
    assert rv._header_path("b/src/sp ace.py\t") == "src/sp ace.py"
    assert rv._header_path("/dev/null") is None
    with pytest.raises(ValueError):
        rv._header_path('"b/unterminated')


def test_quoted_path_diff_verifies_and_blocks(tmp_path: Path) -> None:
    r = tmp_path / "q"
    (r / "src").mkdir(parents=True)
    _git(r, "init", "-q")
    _git(r, "config", "core.autocrlf", "false")
    name = "src/日本.py"
    (r / name).write_bytes(b"def g():\n    return 1\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "base")
    (r / name).write_bytes(b"def g():\n    return 2\n")
    _git(r, "commit", "-qam", "head")
    sha = _git(r, "rev-parse", "HEAD")
    diff = subprocess.run(
        ["git", "-C", str(r), "-c", "core.quotePath=true", "diff", "HEAD~1", "HEAD"],
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    assert '+++ "b/src/\\346\\227\\245\\346\\234\\254.py"' in diff  # Git really quoted it

    received = ReceivedRanges()
    reader = RepoReader([RepoSource("head", r / ".git", sha)], received=received)
    baseline = diff_baseline(diff)
    baseline.record_into(received)
    assert baseline.head_changed == {name: {2}}
    assert baseline.base_lines == {name: {2: "    return 1"}}

    item = EvidenceItem("head", name, 2, 2, "return 2")
    assert check_evidence(item, reader=reader, baseline=baseline, received=received) == "ok"
    element = {
        "class": "correctness",
        "where": f"{name}:2",
        "evidence": [
            {"source": "head", "path": name, "line_start": 2, "line_end": 2, "quote": "return 2"}
        ],
    }
    report, raw = _report([element])
    d = dispose(report, raw, reader=reader, baseline=baseline, received=received)
    assert (d.items[0].disposition, d.items[0].reason) == ("blocking", "evidence_ok")
    assert derive_verdict_disposed(d) is ReviewEvent.REQUEST_CHANGES
