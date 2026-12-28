"""``mindwire secretary-shadow eval`` and its aggregate (PR-5b 2b; Bohr msg-14665 / msg-14667)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from test_secretary_shadow_evaluate import BASE, GO, NOTICE, ORIGIN, P, Rec, T, _go, _msgs, _row

from spirrow_mindwire.secretary_shadow import aggregate as agg
from spirrow_mindwire.secretary_shadow.aggregate import (
    LedgerInput,
    aggregate,
    classify_source,
    evaluate_rows,
    run_eval,
)
from spirrow_mindwire.secretary_shadow.window import PostSource

ADMITTED = {
    "kind": "continue_admitted",
    "project": P,
    "thread": T,
    "relay_msg_id": ORIGIN,
    "report_msg_id": "msg-2",
    "n": 1,
    "cap": 3,
}


def _d1() -> tuple[Rec, dict[str, Any]]:
    r = _go()
    return r, _row(r, _msgs(*BASE, GO, NOTICE))


def test_d1_and_d2_are_assigned_from_the_ledgers() -> None:
    r, stop = _d1()
    assert classify_source(stop, LedgerInput(r.rows), LedgerInput([])) == (
        PostSource.TURN_OUTPUT,
        "d1",
    )
    plain = Rec()
    assert classify_source(stop, LedgerInput(plain.rows), LedgerInput([ADMITTED])) == (
        PostSource.RELAY,
        "d2",
    )


def test_non_naysayer_turn_post_is_not_d1() -> None:
    r = Rec()
    r.launch("P1", "proposer")
    a = r.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="P1")
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch=r.led.epoch)
    stop = _row(r, _msgs(*BASE, GO, NOTICE))
    assert classify_source(stop, LedgerInput(r.rows), LedgerInput([])) == (None, "source_unknown")


def test_both_matches_are_ambiguous() -> None:
    r, stop = _d1()
    assert classify_source(stop, LedgerInput(r.rows), LedgerInput([ADMITTED])) == (
        None,
        "source_ambiguous",
    )


def test_unreadable_ledger_is_kept_apart_from_no_match() -> None:
    """(h), with Einstein round 38 Obj-37-4: a match on one side cannot rule out the other."""
    r, stop = _d1()
    assert classify_source(stop, LedgerInput(r.rows), LedgerInput(None)) == (
        None,
        "source_ledger_unreadable",
    )
    assert classify_source(stop, LedgerInput(None), LedgerInput([ADMITTED])) == (
        None,
        "source_ledger_unreadable",
    )
    assert classify_source(stop, LedgerInput(Rec().rows), LedgerInput([])) == (
        None,
        "source_unknown",
    )


def test_structure_and_body_columns_count_one_stop_once() -> None:
    """(g): STRUCTURE_HOLDS / ABSENT and origin_text_unavailable on one stop, counted once."""
    r, stop = _d1()
    rows = evaluate_rows([stop], LedgerInput(r.rows), LedgerInput([]), run_id="R")
    assert len(rows) == 1
    row = rows[0]
    assert row["type"] == "D-1"
    assert row["structure"]["outcome"] == "structure_holds"
    assert row["structure"]["thread"] == "absent"
    assert row["body"] == {"outcome": "undeterminable", "reason": "origin_text_unavailable"}
    summary = aggregate(rows, run_id="R", malformed=0)
    assert summary["stops"] == 1
    assert summary["structure_by_outcome_reason"] == {"D-1|structure_holds|no_launch_no_post": 1}
    assert summary["structure_by_thread_side"] == {"D-1|absent|no_implementer_post": 1}
    assert summary["body_by_outcome_reason"] == {"D-1|undeterminable|origin_text_unavailable": 1}
    assert summary["candidate"] == "not_evaluated_stage_s"
    assert (summary["precedent"], summary["route_record"]) == ("none", "none")


def test_undeterminable_reasons_stay_apart_from_absent_and_present() -> None:
    r, stop = _d1()
    v2 = {**stop, "stop_row_v": 1}
    rows = evaluate_rows([stop, v2], LedgerInput(r.rows), LedgerInput([]), run_id="R")
    summary = aggregate(rows, run_id="R", malformed=0)
    assert summary["stops"] == 2
    assert summary["structure_by_outcome_reason"] == {
        "D-1|structure_holds|no_launch_no_post": 1,
        "D-1|undeterminable|stop_row_v_unsupported": 1,
    }


def test_out_of_scope_stop_reason_is_counted_not_evaluated() -> None:
    r, stop = _d1()
    other = {**stop, "stop_reason": "stalled_to_human"}
    rows = evaluate_rows([other], LedgerInput(r.rows), LedgerInput([]), run_id="R")
    assert rows[0]["source_reason"] == "stop_reason_out_of_scope"
    assert rows[0]["structure"] is None
    summary = aggregate(rows, run_id="R", malformed=0)
    assert summary["stops"] == 1
    assert summary["by_source_reason"] == {"stop_reason_out_of_scope": 1}
    assert summary["structure_by_outcome_reason"] == {}


def test_eval_stop_reasons_are_conductor_stop_reasons() -> None:
    from spirrow_mindwire.conductor.core import StopReason

    values = {str(v) for v in StopReason}
    assert values >= agg.EVAL_STOP_REASONS
    assert {str(StopReason.HUMAN), str(StopReason.GO_GATE)} == agg.EVAL_STOP_REASONS


def _write(path: Path, rows: list[dict[str, Any]]) -> None:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_eval_writes_no_label_rows(tmp_path: Path) -> None:
    """(i): run_eval appends eval rows and one summary row, never ``kind: "label"``."""
    r, stop = _d1()
    _write(tmp_path / "stop_ledger.jsonl", [stop])
    _write(tmp_path / "turn_ledger.jsonl", r.rows)
    with (tmp_path / "stop_ledger.jsonl").open("a", encoding="utf-8") as fh:
        fh.write("not json\n")
    summary = run_eval(tmp_path, run_id="R1")
    out = [
        json.loads(x)
        for x in (tmp_path / "secretary_shadow.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert [o["kind"] for o in out] == ["eval", "summary"]
    assert all(o["run_id"] == "R1" for o in out)
    assert not any(o["kind"] == "label" for o in out)
    assert summary["stops"] == 1 and summary["malformed_stop_lines"] == 1
    assert out[0]["type"] == "D-1"


def test_unreadable_turn_ledger_file_is_source_ledger_unreadable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _r, stop = _d1()
    _write(tmp_path / "stop_ledger.jsonl", [stop])
    real = agg._read_jsonl

    def fake(path: Path) -> tuple[list[dict[str, Any]], int]:
        if path.name == "turn_ledger.jsonl":
            raise PermissionError("denied")
        return real(path)

    monkeypatch.setattr(agg, "_read_jsonl", fake)
    summary = run_eval(tmp_path, run_id="R")
    assert summary["by_source_reason"] == {"source_ledger_unreadable": 1}
    assert summary["structure_by_outcome_reason"] == {
        "None|undeterminable|source_ledger_unreadable": 1
    }


def test_cli_eval_prints_summary(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    from spirrow_mindwire.cli import main

    with pytest.raises(SystemExit) as exc:
        main(["secretary-shadow", "eval", "--state-dir", str(tmp_path)])
    assert exc.value.code == 0
    printed = json.loads(capsys.readouterr().out)
    assert printed["kind"] == "summary" and printed["stops"] == 0


# --- PR #778 gate round 1 ---------------------------------------------------------------


def test_malformed_source_ledger_line_is_unreadable(tmp_path: Path) -> None:
    """Finding 1: a valid D-1 match plus a truncated continuation line cannot rule out D-2."""
    r, stop = _d1()
    _write(tmp_path / "stop_ledger.jsonl", [stop])
    _write(tmp_path / "turn_ledger.jsonl", r.rows)
    from spirrow_mindwire.config import CONTINUATION_LEDGER_FILENAME

    (tmp_path / CONTINUATION_LEDGER_FILENAME).write_text(
        '{"kind": "continue_admitted", "project": "' + P + '", "thr\n', encoding="utf-8"
    )
    summary = run_eval(tmp_path, run_id="R")
    assert summary["by_source_reason"] == {"source_ledger_unreadable": 1}
    assert agg._read_ledger(tmp_path / CONTINUATION_LEDGER_FILENAME) == LedgerInput(None)


def test_malformed_turn_ledger_line_is_unreadable(tmp_path: Path) -> None:
    """Finding 1, the turn side: a valid D-2 match plus a broken R-turn line."""
    _r, stop = _d1()
    (tmp_path / "turn_ledger.jsonl").write_text("{broken\n", encoding="utf-8")
    assert agg._read_ledger(tmp_path / "turn_ledger.jsonl") == LedgerInput(None)
    assert classify_source(stop, LedgerInput(None), LedgerInput([ADMITTED])) == (
        None,
        "source_ledger_unreadable",
    )


@pytest.mark.parametrize("field", ["origin_msg_id", "project", "thread"])
@pytest.mark.parametrize("value", ["missing", None, ""])
def test_incomplete_stop_identity_matches_nothing(field: str, value: Any) -> None:
    """Finding 2: a missing/null/empty identifier on both sides must not match through ``None``."""
    r, stop = _d1()
    bad_stop = dict(stop)
    if value == "missing":
        bad_stop.pop(field, None)
    else:
        bad_stop[field] = value
    bad_admitted = {k: v for k, v in ADMITTED.items() if k != "relay_msg_id"}
    bad_admitted[field if field != "origin_msg_id" else "relay_msg_id"] = None
    for cont in ([ADMITTED], [bad_admitted]):
        assert classify_source(bad_stop, LedgerInput(r.rows), LedgerInput(cont)) == (
            None,
            "source_identity_incomplete",
        )
    rows = evaluate_rows([bad_stop], LedgerInput(r.rows), LedgerInput([bad_admitted]), run_id="R")
    assert rows[0]["type"] is None
    assert rows[0]["structure"] == {
        "outcome": "undeterminable",
        "reason": "source_identity_incomplete",
    }


def test_admitted_row_without_relay_msg_id_is_not_d2() -> None:
    """Finding 2: a ``continue_admitted`` with a null ``relay_msg_id`` is no evidence."""
    _r, stop = _d1()
    no_id = {**ADMITTED, "relay_msg_id": None}
    assert classify_source(stop, LedgerInput(Rec().rows), LedgerInput([no_id])) == (
        None,
        "source_unknown",
    )


def test_wrong_typed_source_identifiers_are_unreadable() -> None:
    """Finding 3: wrong-typed identifiers become unreadable, never a ``TypeError``."""
    r, stop = _d1()
    done = next(x for x in r.rows if x.get("kind") == "post_done")
    bad_attempt = [*r.rows, {**done, "post_attempt_id": [[], 1]}]
    launch = next(x for x in r.rows if x.get("kind") == "launch_attempt")
    bad_launch = [*r.rows, {**launch, "turn_id": ["x"]}]
    # A stop of another thread (gate round 3 advisory): the malformed row is in thread T,
    # yet it makes the ledger unreadable for this stop too; with clean ledgers it is
    # ``source_unknown``.
    other = {**stop, "thread": "T-other"}
    clean = evaluate_rows([other], LedgerInput(r.rows), LedgerInput([]), run_id="R")
    assert [o["source_reason"] for o in clean] == ["source_unknown"]
    for rows in (bad_attempt, bad_launch):
        assert classify_source(stop, LedgerInput(rows), LedgerInput([])) == (
            None,
            "source_ledger_unreadable",
        )
        out = evaluate_rows([stop, other], LedgerInput(rows), LedgerInput([]), run_id="R")
        assert [o["source_reason"] for o in out] == ["source_ledger_unreadable"] * 2


def test_wrong_typed_relay_msg_id_makes_d2_unreadable() -> None:
    """Gate round 2, finding 1: a valid D-1 match plus a list-valued ``relay_msg_id``
    cannot rule out a double match, so it is unreadable, never a definitive ``d1``."""
    r, stop = _d1()
    other = {**stop, "thread": "T-other"}  # cross-thread scope (gate round 3 advisory)
    clean = evaluate_rows([other], LedgerInput(r.rows), LedgerInput([ADMITTED]), run_id="R")
    assert [o["source_reason"] for o in clean] == ["source_unknown"]
    for bad in (
        {**ADMITTED, "relay_msg_id": [ORIGIN]},
        {**ADMITTED, "thread": [T]},
        {**ADMITTED, "project": {"p": P}},
    ):
        assert classify_source(stop, LedgerInput(r.rows), LedgerInput([bad])) == (
            None,
            "source_ledger_unreadable",
        )
        out = evaluate_rows([stop, other], LedgerInput(r.rows), LedgerInput([bad]), run_id="R")
        assert [o["source_reason"] for o in out] == ["source_ledger_unreadable"] * 2


def test_d2_runs_end_to_end_through_run_eval(tmp_path: Path) -> None:
    """Finding 4: a D-2 stop reaches ``evaluate_stop`` as RELAY (reference_only), body null."""
    from spirrow_mindwire.config import CONTINUATION_LEDGER_FILENAME

    r = Rec()
    a = r.led.post_begin(project=P, thread=T, post_kind="relay", relay_target="Heisenberg")
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch=r.led.epoch)
    stop = _row(r, _msgs(*BASE, GO, NOTICE))
    _write(tmp_path / "stop_ledger.jsonl", [stop])
    _write(tmp_path / "turn_ledger.jsonl", r.rows)
    _write(tmp_path / CONTINUATION_LEDGER_FILENAME, [ADMITTED])
    summary = run_eval(tmp_path, run_id="R")
    out = [
        json.loads(x)
        for x in (tmp_path / "secretary_shadow.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    ev = out[0]
    assert ev["type"] == "D-2" and ev["source_reason"] == "d2"
    assert ev["structure"]["outcome"] == "reference_only"
    assert ev["structure"]["thread"] == "absent"
    assert ev["body"] is None
    assert summary["stops"] == 1
    assert summary["by_source_reason"] == {"d2": 1}
    reason = ev["structure"]["reason"]
    assert summary["structure_by_outcome_reason"] == {f"D-2|reference_only|{reason}": 1}
    assert summary["structure_by_thread_side"] == {
        f"D-2|absent|{ev['structure']['thread_reason']}": 1
    }
    assert summary["body_by_outcome_reason"] == {}
