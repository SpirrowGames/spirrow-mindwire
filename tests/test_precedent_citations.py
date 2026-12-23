"""T-discretion-precedents-inject-into-role-turns PR-2: ``PRECEDENT:`` citations in the audit log.

Design: Bohr msg-11551 D-3 (rev.1), msg-11553 D-3 / Obj-1-3 / Obj-1-4 / 受け入れテスト PR-2 (rev.2),
msg-11771 (PR-2 scope: record locally, keep a citation the turn was not shown as a mismatch).
Naysayer go: Einstein msg-11772 / msg-11780 / the re-issued go after msg-11927.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from test_conductor_core import _ROSTER as ROSTER
from test_conductor_core import _attested, _FakeChatroomMcp, _ScriptedDispatcher, _thread_ref

from spirrow_mindwire import precedents as prec
from spirrow_mindwire.conductor.core import Conductor
from spirrow_mindwire.decision_log_audit import audit_thread
from spirrow_mindwire.tier_c_admission_gate import LogKind
from spirrow_mindwire.tier_c_decisions_log import (
    EXTRACTED_KEY_KINDS,
    decision_log_entries,
    logged_decision_keys,
    precedent_violation_entries,
    scan_decision_lines,
)
from spirrow_mindwire.value_objects import Role

NOW = datetime(2026, 12, 11, 6, 0, tzinfo=UTC)
PROJECT = "spirrow-mindwire"


def _row(pid: str, *, version: int = 1) -> dict[str, Any]:
    return {
        "precedent_id": pid,
        "version": version,
        "status": "active",
        "kind": "no_ask",
        "narrows": "rule_2",
        "principle": f"principle of {pid}",
        "applies_when": [f"applies {pid}"],
        "does_not_apply_when": [f"not {pid}"],
        "projects": [PROJECT],
    }


class _Source:
    def __init__(self, rows: list[dict[str, Any]] | None) -> None:
        self.rows = rows

    def fetch(self, project: str) -> prec.RawPrecedentSet | None:
        if self.rows is None:
            return None
        return prec.RawPrecedentSet(rows=self.rows, precedents_hash=prec.precedents_hash(self.rows))


def _prepared(tmp_path: Path, rows: list[dict[str, Any]] | None) -> prec.PrecedentsInjector:
    """An injector whose state dir holds the snapshot of ``rows`` (``None`` = no source)."""
    return prec.PrecedentsInjector(_Source(rows), tmp_path / "state")


def _ok_marker(injector: prec.PrecedentsInjector) -> str:
    prepared = injector.prepare(
        project=PROJECT, thread_id="T-x", trigger_msg_id="m0", role=Role.IMPLEMENTER
    )
    assert prepared.state is prec.FetchState.OK
    return prepared.marker


def _entries(
    body: str,
    *,
    load: prec.SnapshotLoader | None = None,
    role: Role = Role.IMPLEMENTER,
) -> list[dict[str, Any]]:
    scan = scan_decision_lines(body)
    marker = prec.parse_precedents_marker(body)
    out = decision_log_entries(
        scan, author="Heisenberg", author_role=role, now=NOW, marker=marker, load_snapshot=load
    )
    return [dict(e.payload) for e in out]


def _loader(rows: Sequence[Mapping[str, Any]]) -> prec.SnapshotLoader:
    def _load(_hash: str) -> Sequence[Mapping[str, Any]]:
        return rows

    return _load


_OK_MARKER = prec.render_precedents_marker(prec.FetchState.OK, "a" * 64, "b" * 64)


# --------------------------------------------------------------------------- grammar (pure)


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("cheap PRECEDENT: P-1@v2", ("P-1@v2", "P-1", 2)),
        ("cheap PRECEDENT:P-1@v2", ("P-1@v2", "P-1", 2)),
        ("PRECEDENT: P-1@v2", ("P-1@v2", "P-1", 2)),
        ("cheap PRECEDENT: verimend.tests-1", ("verimend.tests-1", "verimend.tests-1", None)),
        ("cheap PRECEDENT: P-1@vX", ("P-1@vX", None, None)),
        ("cheap PRECEDENT: @v2", ("@v2", None, None)),
        ("cheap PRECEDENT:", ("", None, None)),
    ],
)
def test_citation_is_read_from_the_end_of_the_reason(
    reason: str, expected: tuple[str, str | None, int | None]
) -> None:
    citation = prec.parse_precedent_citation(reason)
    assert citation is not None
    assert (citation.token, citation.precedent_id, citation.version) == expected


@pytest.mark.parametrize(
    "reason",
    [
        "the PRECEDENT: P-1@v2 line comes later in the reason",
        "cheap, fixed in the same PR",
        "cheap NOTPRECEDENT: P-1@v2",
        "cheap `PRECEDENT: P-1@v2` in backticks",
    ],
)
def test_a_precedent_word_not_at_the_end_is_not_a_citation(reason: str) -> None:
    assert prec.parse_precedent_citation(reason) is None


def test_reason_and_key_stay_verbatim_so_u4b_recount_is_unchanged() -> None:
    """rev.1 D-3: the line-shape check is unchanged; the citation is extra columns, not a cut."""
    (line,) = scan_decision_lines("DECIDED: add 3 cases — approved tests PRECEDENT: P-1@v1").lines
    assert line.reason == "approved tests PRECEDENT: P-1@v1"
    assert line.precedent == prec.PrecedentCitation("P-1@v1", "P-1", 1)
    msg = {
        "msg_id": "m1",
        "author": "Heisenberg",
        "content": "DECIDED: add 3 cases — approved tests PRECEDENT: P-1@v1",
    }
    logged = Counter({("m1", "DECIDED", "add 3 cases", "approved tests PRECEDENT: P-1@v1"): 1})
    audit = audit_thread(
        thread="T-x",
        status="active",
        messages=[msg],
        logged=logged,
        roster=ROSTER,
    )
    assert audit.clean


# --------------------------------------------------------------------------- resolution (pure)


def test_matching_id_and_version_resolves() -> None:
    body = f"DECIDED: a — b PRECEDENT: P-1@v1\n\nNEXT: Einstein\n\n{_OK_MARKER}"
    (row,) = _entries(body, load=_loader([_row("P-1")]))
    assert row["precedent_id"] == "P-1"
    assert row["precedent_version"] == 1
    assert row["precedent_status"] == "resolved"
    assert row["precedent_unresolved"] is False


def test_other_version_and_missing_version_stay_unresolved() -> None:
    """rev.2 受け入れテスト PR-2: v1 injected, v2 cited -> unresolved; no @v -> unresolved."""
    body = (
        "DECIDED: a — b PRECEDENT: P-1@v2\nDECIDED: c — d PRECEDENT: P-1\n\n"
        f"NEXT: Einstein\n\n{_OK_MARKER}"
    )
    v2, bare = _entries(body, load=_loader([_row("P-1", version=1)]))
    assert (v2["precedent_status"], v2["precedent_unresolved"]) == ("not_in_snapshot", True)
    assert (bare["precedent_status"], bare["precedent_unresolved"]) == ("no_version", True)
    assert bare["precedent_id"] == "P-1"
    assert bare["precedent_version"] is None


def _raise(_hash: str) -> Sequence[Mapping[str, Any]]:
    raise FileNotFoundError("gone")


@pytest.mark.parametrize(
    ("line", "marker", "load", "status"),
    [
        ("DECIDED: a — b PRECEDENT: P-1@vZ", _OK_MARKER, _loader([_row("P-1")]), "malformed"),
        ("DECIDED: a — b PRECEDENT: P-1", _OK_MARKER, _loader([_row("P-1")]), "no_version"),
        ("DECIDED: a — b PRECEDENT: P-1@v1", "", _loader([_row("P-1")]), "no_marker"),
        (
            "DECIDED: a — b PRECEDENT: P-1@v1",
            prec.render_precedents_marker(prec.FetchState.NO_SOURCE, None, None),
            _loader([_row("P-1")]),
            "not_injected",
        ),
        (
            "DECIDED: a — b PRECEDENT: P-1@v1",
            prec.render_precedents_marker(prec.FetchState.INVALID, None, None),
            _loader([_row("P-1")]),
            "not_injected",
        ),
        ("DECIDED: a — b PRECEDENT: P-1@v1", _OK_MARKER, None, "no_snapshot_store"),
        ("DECIDED: a — b PRECEDENT: P-1@v1", _OK_MARKER, _raise, "snapshot_unreadable"),
        ("DECIDED: a — b PRECEDENT: P-9@v1", _OK_MARKER, _loader([_row("P-1")]), "not_in_snapshot"),
    ],
)
def test_every_unmatched_citation_is_kept_with_its_cause(
    line: str, marker: str, load: prec.SnapshotLoader | None, status: str
) -> None:
    """rev.2 Obj-1-3 / msg-11771: an unmatched citation is written, flagged and explained."""
    (row,) = _entries(f"{line}\n\nNEXT: Einstein\n\n{marker}", load=load)
    assert row["precedent_status"] == status
    assert row["precedent_unresolved"] is True
    assert row["what"] == "a"
    assert "precedent_citation" in row


@pytest.mark.parametrize(
    "bad",
    [
        {"precedent_id": "P-1", "version": 1.9},
        {"precedent_id": "P-1", "version": True},
        {"precedent_id": "P-1", "version": "1"},
        {"precedent_id": 1, "version": 1},
        {"precedent_id": "", "version": 1},
    ],
)
def test_malformed_snapshot_row_is_unreadable_never_a_match(bad: dict[str, Any]) -> None:
    """PR #717 gate: a row needing coercion (1.9 / true -> 1) must not resolve ``P-1@v1``."""
    body = f"DECIDED: a — b PRECEDENT: P-1@v1\n\nNEXT: Einstein\n\n{_OK_MARKER}"
    (row,) = _entries(body, load=_loader([bad]))
    assert row["precedent_status"] == "snapshot_unreadable"
    assert row["precedent_unresolved"] is True


def test_resolution_reads_the_injected_hash_not_the_full_set_hash() -> None:
    """PR #717 gate: P-2 is in the full set but was withheld from the turn; only P-1 was shown.

    The loader answers each hash with different rows, so a resolver that looked the citation up
    under ``precedents_hash`` (the full set) would resolve P-2 and fail this test.
    """
    full_hash, injected_hash = "a" * 64, "b" * 64
    marker = prec.render_precedents_marker(prec.FetchState.OK, full_hash, injected_hash)
    snapshots = {full_hash: [_row("P-1"), _row("P-2")], injected_hash: [_row("P-1")]}
    seen: list[str] = []

    def _load(h: str) -> Sequence[Mapping[str, Any]]:
        seen.append(h)
        return snapshots[h]

    body = (
        "DECIDED: a — b PRECEDENT: P-1@v1\nDECIDED: c — d PRECEDENT: P-2@v1\n\n"
        f"NEXT: Einstein\n\n{marker}"
    )
    injected, withheld = _entries(body, load=_load)
    assert (injected["precedent_status"], injected["precedent_unresolved"]) == ("resolved", False)
    assert (withheld["precedent_status"], withheld["precedent_unresolved"]) == (
        "not_in_snapshot",
        True,
    )
    assert set(seen) == {injected_hash}


def test_marker_columns_are_copied_and_absent_without_a_marker() -> None:
    (ok,) = _entries(f"DECIDED: a — b\n\n{_OK_MARKER}")
    assert ok["precedents_state"] == "ok"
    assert ok["precedents_hash"] == "a" * 64
    assert ok["precedents_injected_hash"] == "b" * 64
    assert "precedent_id" not in ok
    no_source = prec.render_precedents_marker(prec.FetchState.NO_SOURCE, None, None)
    (ns,) = _entries(f"DECIDED: a — b\n\n{no_source}")
    assert ns["precedents_state"] == "no_source"
    assert "precedents_hash" not in ns
    assert "precedents_injected_hash" not in ns
    (bare,) = _entries("DECIDED: a — b")
    assert set(bare) == {"ts", "author", "author_role", "what", "reason"}


def test_violation_entries_refuse_every_role_but_the_naysayer() -> None:
    scan = scan_decision_lines("DECIDED: a — b PRECEDENT: P-1@v1")
    with pytest.raises(ValueError, match="naysayer"):
        precedent_violation_entries(scan, author="Bohr", author_role=Role.PROPOSER, now=NOW)
    (entry,) = precedent_violation_entries(
        scan, author="Einstein", author_role=Role.NAYSAYER, now=NOW
    )
    assert entry.kind is LogKind.PRECEDENT_BY_NAYSAYER


# --------------------------------------------------------------------------- conductor extraction


def _log(tmp_path: Path) -> Path:
    return tmp_path / "state" / "tier_c_decisions_log.jsonl"


def _rows(log_path: Path) -> list[dict[str, Any]]:
    if not log_path.exists():
        return []
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]


async def _run(
    log_path: Path,
    *,
    head: str,
    head_author: str,
    injector: prec.PrecedentsInjector | None,
    runs: int = 1,
) -> Conductor:
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content="design\n\nNEXT: Einstein")
    mcp.seed(author="Einstein", content=_attested("critique\n\nNEXT: Bohr"))
    mcp.seed(author=head_author, content=head)
    conductor = Conductor(
        mcp=mcp,
        dispatcher=_ScriptedDispatcher(mcp, {}),
        thread_ref=_thread_ref(),
        roster=ROSTER,
        naysayer_identity="Einstein",
        max_rounds=1,
        decisions_log_path=log_path,
        precedents_injector=injector,
    )
    for _ in range(runs):
        await conductor.run()
    return conductor


@pytest.mark.anyio
async def test_conductor_resolves_a_citation_through_the_injected_snapshot(tmp_path: Path) -> None:
    injector = _prepared(tmp_path, [_row("P-1"), _row("P-2", version=3)])
    marker = _ok_marker(injector)
    head = (
        "done\n\nDECIDED: added 3 cases — approved tests PRECEDENT: P-2@v3\n"
        "DECIDED: kept the helper — unrelated\n\nTIER-C: merge-protected\nNEXT: human\n\n"
        f"{marker}"
    )
    log_path = _log(tmp_path)
    await _run(log_path, head=head, head_author="Heisenberg", injector=injector)
    cited, plain = (r for r in _rows(log_path) if r["kind"] == "DECIDED")
    assert cited["precedent_status"] == "resolved"
    assert cited["precedent_unresolved"] is False
    assert (cited["precedent_id"], cited["precedent_version"]) == ("P-2", 3)
    assert cited["precedents_state"] == "ok"
    assert "precedent_id" not in plain
    assert plain["precedents_state"] == "ok"
    # PR-4 D4-3: a real conductor row carries the project and builds magickit B-7's record,
    # with the version the citation itself named.
    from spirrow_mindwire.precedent_usages import usage_record

    assert isinstance(cited.get("project"), str) and cited["project"]
    record = usage_record(cited)
    assert record is not None
    assert (record["project"], record["msg_id"], record["precedent_id"], record["version"]) == (
        cited["project"],
        cited["msg_id"],
        "P-2",
        3,
    )
    assert record["precedents_hash"] == cited["precedents_hash"]


@pytest.mark.anyio
async def test_citation_under_no_source_is_logged_as_a_mismatch(tmp_path: Path) -> None:
    """msg-11771: with NoPrecedentSource nothing is injected, so a cited id is a mismatch that
    is written to the log, never dropped."""
    injector = _prepared(tmp_path, None)
    marker = prec.render_precedents_marker(prec.FetchState.NO_SOURCE, None, None)
    head = (
        f"done\n\nDECIDED: skip the ask — routine PRECEDENT: P-1@v1\n\nNEXT: Einstein\n\n{marker}"
    )
    log_path = _log(tmp_path)
    await _run(log_path, head=head, head_author="Bohr", injector=injector)
    (row,) = _rows(log_path)
    assert row["kind"] == "DECIDED"
    assert row["author_role"] == "proposer"
    assert row["precedent_id"] == "P-1"
    assert row["precedent_unresolved"] is True
    assert row["precedent_status"] == "not_injected"
    assert row["precedents_state"] == "no_source"


@pytest.mark.anyio
async def test_naysayer_citation_is_a_violation_row_written_once(tmp_path: Path) -> None:
    """rev.2 受け入れテスト PR-2 / Obj-1-4: kept as PRECEDENT_BY_NAYSAYER, never a DECIDED row,
    never in the U4b key set, and not written twice over repeated runs."""
    head = _attested(
        "review\n\nDECIDED: no ask needed — routine PRECEDENT: P-1@v1\n"
        "DECIDED: quoting Bohr — no citation here\n\nNEXT: Bohr"
    )
    log_path = _log(tmp_path)
    await _run(log_path, head=head, head_author="Einstein", injector=None)
    await _run(log_path, head=head, head_author="Einstein", injector=None)
    rows = _rows(log_path)
    assert [r["kind"] for r in rows] == ["PRECEDENT_BY_NAYSAYER"]
    (row,) = rows
    assert row["author_role"] == "naysayer"
    assert row["decision_kind"] == "DECIDED"
    assert (row["precedent_id"], row["precedent_version"]) == ("P-1", 1)
    assert "precedent_status" not in row
    thread = _thread_ref().thread_id
    assert sum(logged_decision_keys(log_path, thread=thread).values()) == 0
    assert (
        sum(logged_decision_keys(log_path, thread=thread, kinds=EXTRACTED_KEY_KINDS).values()) == 1
    )


@pytest.mark.anyio
async def test_naysayer_quote_without_citation_still_writes_nothing(tmp_path: Path) -> None:
    head = _attested("Bohr's line reads:\nDECIDED: drop §2.7 — drift risk\n\nNEXT: Bohr")
    log_path = _log(tmp_path)
    conductor = await _run(log_path, head=head, head_author="Einstein", injector=None)
    assert _rows(log_path) == []
    assert conductor.decision_log_counts == {}
