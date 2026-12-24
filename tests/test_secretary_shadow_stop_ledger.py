"""R-stop pure parts (msg-13474 G3 reference, msg-12851 / msg-12853 row fields)."""

from __future__ import annotations

import json

from spirrow_mindwire.secretary_shadow.stop_ledger import (
    STOP_ROW_V,
    G3Result,
    InspectedRange,
    build_stop_row,
    g3_reference,
)
from spirrow_mindwire.secretary_shadow.turn_ledger import LedgerSnapshot


def _res(head: str = "msg-1", **kw: object) -> G3Result:
    return G3Result(head_msg_id=head, vetoed=False, ask_score=0.1, **kw)  # type: ignore[arg-type]


def test_g3_reference_states() -> None:
    # Off the path: not_evaluated even when a result exists — never decided from memory alone.
    off = g3_reference(g3_on_path=False, origin_msg_id="msg-1", result=_res())
    assert off["state"] == "not_evaluated"
    assert off["vetoed"] is None and off["head_msg_id"] is None

    none = g3_reference(g3_on_path=True, origin_msg_id="msg-1", result=None)
    assert none["state"] == "missing" and none["missing_reason"] == "no_result"

    other = g3_reference(g3_on_path=True, origin_msg_id="msg-1", result=_res("msg-0"))
    assert other["state"] == "missing" and other["missing_reason"] == "other_head"
    assert other["vetoed"] is None and other["head_msg_id"] == "msg-0"

    empty_origin = g3_reference(g3_on_path=True, origin_msg_id="", result=_res(""))
    assert empty_origin["state"] == "missing"

    ok = g3_reference(
        g3_on_path=True,
        origin_msg_id="msg-1",
        result=_res(close_reason="veto:0.90", matched_rule="rule_3", should_ask_human=True),
    )
    assert ok["state"] == "evaluated"
    assert ok["vetoed"] is False and ok["ask_score"] == 0.1
    assert ok["close_reason"] == "veto:0.90"
    assert ok["matched_rule"] == "rule_3" and ok["should_ask_human"] is True


def test_g3_reference_keeps_absent_decider_fields_null() -> None:
    ok = g3_reference(g3_on_path=True, origin_msg_id="msg-1", result=_res())
    assert ok["state"] == "evaluated"
    assert ok["matched_rule"] is None and ok["should_ask_human"] is None


def test_g3_reference_has_same_keys_in_every_state() -> None:
    keys = {
        frozenset(g3_reference(g3_on_path=p, origin_msg_id="msg-1", result=r))
        for p, r in [(False, None), (True, None), (True, _res("x")), (True, _res())]
    }
    assert len(keys) == 1


def test_build_stop_row_fields() -> None:
    g3 = g3_reference(g3_on_path=False, origin_msg_id="msg-1", result=None)
    row = build_stop_row(
        project="p",
        thread="T",
        origin_msg_id="msg-1",
        origin_sha256="ab" * 32,
        stop_msg_id=None,
        observed_at="2026-12-24T00:00:00Z",
        stop_reason="human",
        boundary=LedgerSnapshot(epoch="E", max_seq=7, unwritten_pending=True),
        control="run",
        s2_applied=False,
        common_exclusion_hit=False,
        inspected=InspectedRange(
            first_msg_id="msg-0", last_msg_id="msg-1", count=2, whole_thread=True
        ),
        g3=g3,
    )
    assert row["stop_row_v"] == STOP_ROW_V
    assert row["epoch"] == "E" and row["max_seq"] == 7 and row["unwritten_pending"] is True
    assert row["stop_msg_id"] is None
    assert row["order"] == ["origin", "stop"]
    assert row["inspected"] == {
        "first_msg_id": "msg-0",
        "last_msg_id": "msg-1",
        "count": 2,
        "whole_thread": True,
    }
    assert row["g3"]["state"] == "not_evaluated"
    json.dumps(row)  # serialisable as one JSONL row
