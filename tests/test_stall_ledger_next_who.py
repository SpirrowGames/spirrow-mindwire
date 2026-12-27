"""T-stall-ledger-rows-carry-next-who: each PUT stop row carries who moves next, as a fixed token.

The receiver (magickit, msg-3854) takes ``next_who`` as an optional key and counts a row with no
value, or an unknown one, as undecidable. So the sender omits the key whenever one ``Who`` cannot
be named: no cause, a cause whose step is unknown, or causes that name different ``Who``.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from spirrow_mindwire.stall_ledger import board, standing
from spirrow_mindwire.stall_ledger.adapters import ProjectControl
from spirrow_mindwire.stall_ledger.notify import OpenStop, open_stops
from spirrow_mindwire.stall_ledger.playbook import (
    PLAYBOOK,
    Finding,
    Play,
    Who,
    diagnose,
    markdown_table,
)
from spirrow_mindwire.stall_ledger.reasons import StateFiles
from spirrow_mindwire.stall_ledger.scope import LoopScope

NOW = datetime(2026, 12, 27, 4, 0, tzinfo=UTC)


def _code(who: Who | None) -> str:
    return next(code for code, play in PLAYBOOK.items() if play.who is who)


def _files(**kw: Any) -> StateFiles:
    return StateFiles(
        quarantine=kw.pop("quarantine", {}),
        retry_pending={},
        dirty_clones=kw.pop("dirty_clones", {}),
        head_skip={},
        inflight={},
        **kw,
    )


def _row(stop: OpenStop) -> dict[str, Any]:
    (row,) = board.payload([stop], {}, now=NOW)["stops"]
    assert isinstance(row, dict)
    return row


# ── the wire values ───────────────────────────────────────────────────────────────────


def test_every_who_has_its_fixed_wire_token() -> None:
    assert {w: w.wire for w in Who} == {
        Who.TAKAHITO: "takahito",
        Who.DIRECT: "direct_session",
        Who.LOOP: "loop",
    }
    assert all(play.who is None or play.who.wire for play in PLAYBOOK.values())


def test_the_display_words_are_unchanged() -> None:
    assert [w.value for w in Who] == ["Takahito", "tomtebo の直接セッション", "ループ"]
    assert "| takahito |" not in markdown_table() and "| direct_session |" not in markdown_table()


# ── diagnose: one Who or none ─────────────────────────────────────────────────────────


@pytest.mark.parametrize("who", list(Who))
def test_a_single_cause_names_its_who(who: Who) -> None:
    assert diagnose([Finding(_code(who))]).next_who is who


def test_several_causes_with_the_same_who_name_it() -> None:
    codes = [c for c, p in PLAYBOOK.items() if p.who is Who.DIRECT][:2]
    assert len(codes) == 2
    assert diagnose([Finding(c) for c in codes]).next_who is Who.DIRECT


@pytest.mark.parametrize(
    ("a", "b"),
    [(Who.TAKAHITO, Who.DIRECT), (Who.TAKAHITO, Who.LOOP), (Who.DIRECT, Who.LOOP)],
)
def test_mixed_whos_name_none_even_when_both_need_a_person(a: Who, b: Who) -> None:
    """Advisory 1 (Einstein): TAKAHITO + DIRECT is undecidable too; no precedence is invented."""
    diagnosis = diagnose([Finding(_code(a)), Finding(_code(b))])
    assert diagnosis.next_who is None
    assert " / " in diagnosis.next_action  # both steps are still in the words


def test_an_unknown_step_mixed_in_names_none(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setitem(PLAYBOOK, "_unknown_step", Play("r", None, "a"))
    assert diagnose([Finding("_unknown_step")]).next_who is None
    assert diagnose([Finding(_code(Who.DIRECT)), Finding("_unknown_step")]).next_who is None


def test_no_cause_names_none() -> None:
    assert diagnose([], unknown_facts=["x"]).next_who is None


# ── the PUT row ───────────────────────────────────────────────────────────────────────


def _stop(next_who: Who | None) -> OpenStop:
    return OpenStop(
        notice_id="u@x",
        unit="thread:p/T",
        since=NOW - timedelta(hours=1),
        next_token="Bohr",
        reason="r",
        next_action="a",
        next_who=next_who,
    )


@pytest.mark.parametrize("who", list(Who))
def test_the_row_carries_the_wire_token(who: Who) -> None:
    assert _row(_stop(who)) == {
        "unit": "thread:p/T",
        "since": "2026-12-27T03:00:00Z",
        "next": "Bohr",
        "reason": "r",
        "next_action": "a",
        "next_who": who.wire,
    }


def test_no_who_leaves_the_key_out() -> None:
    row = _row(_stop(None))
    assert "next_who" not in row
    assert set(row) == {"unit", "since", "next", "reason", "next_action"}


def test_blind_rows_carry_no_who() -> None:
    body = board.payload([], {"chatroom:p": ("http_error", NOW)}, now=NOW)
    assert all("next_who" not in row for row in body["blind"])
    assert body["schema"] == 1


# ── advisory 2: from the place a stop is made to the PUT row ──────────────────────────


def _envelope(key: str, evidence: dict[str, Any]) -> dict[str, Any]:
    return {"records": {key: {"evidence": evidence, "stall_epoch_start": "e"}}, "thread_heads": {}}


def _ledger(key: str, evidence: dict[str, Any], files: StateFiles) -> OpenStop:
    (stop,) = open_stops(
        _envelope(key, evidence), files=files, scope=LoopScope(("p",), ()), now=NOW
    )
    return stop


def test_a_ledger_stop_carries_its_who_to_the_row() -> None:
    files = _files(quarantine={"p/T": {"failure_class": "turn_timeout"}})
    stop = _ledger("quarantine:p/T", {}, files)
    assert _row(stop)["next_who"] == PLAYBOOK["quarantined"].who.wire  # type: ignore[union-attr]


def test_a_ledger_stop_with_no_cause_has_no_key() -> None:
    stop = _ledger("pr:o/r#1", {"motion_at_open": "2026-12-27T00:00:00Z"}, _files())
    assert stop.causes == () and "next_who" not in _row(stop)


def test_a_note_replaced_by_unknown_drops_the_who() -> None:
    """reasons.explain keeps an old note's words with 不明: the who goes with the step."""
    stop = _ledger("pr:o/r#1", {"note": "an old note"}, _files())
    assert stop.reason == "an old note" and "next_who" not in _row(stop)


def _expect(code: str) -> str:
    who = PLAYBOOK[code].who
    assert who is not None
    return who.wire


def test_a_clone_stop_carries_its_who() -> None:
    files = _files(dirty_clones={"k": {"repo_dir": "C:/x", "reason": "dirty", "since": "x"}})
    (stop,) = standing.clone_stops(files, now=NOW)
    assert _row(stop)["next_who"] == _expect(stop.causes[0])


def test_a_hold_stop_carries_its_who() -> None:
    controls = {"p": ProjectControl(held=True, run_since=None, held_since=NOW - timedelta(days=4))}
    (stop,) = standing.hold_stops(controls, now=NOW)
    assert _row(stop)["next_who"] == _expect("hold")


def test_a_spawn_refused_stop_carries_its_who() -> None:
    files = _files(spawn_refused={"p/T": {"role": "naysayer", "first_at": "2026-12-27T01:00:00Z"}})
    (stop,) = standing.spawn_refused_stops(files, now=NOW)
    assert _row(stop)["next_who"] == _expect("spawn_refused")


def test_a_sweep_deferral_stop_carries_its_who() -> None:
    files = _files(launch_deferred={"host:x": {"cause": "x", "since": "2026-12-27T01:00:00Z"}})
    (stop,) = standing.sweep_deferral_stops(files, now=NOW)
    assert _row(stop)["next_who"] == _expect(stop.causes[0])


def test_an_unwoken_stop_carries_its_who() -> None:
    rows = {
        "thread:p/T": {
            "head": "msg-1",
            "trigger": "pr:o/r#1",
            "held_since": "2026-12-26T00:00:00Z",
            "wake": "Bohr",
        }
    }
    heads = {"thread:p/T": {"last_msg_id": "msg-1"}}
    (stop,) = standing.unwoken_stops(rows, heads, now=NOW)
    assert _row(stop)["next_who"] == _expect("blocked_on_unwoken")


def _sole_wire(stop: OpenStop) -> str:
    """The wire token the stop's causes agree on; the test is void unless they agree on one."""
    whos = {PLAYBOOK[code].who for code in stop.causes}
    assert len(whos) == 1, stop.causes
    (who,) = whos
    assert who is not None, stop.causes
    return who.wire


def test_a_held_back_thread_stop_carries_its_who() -> None:
    """early_thread_stops, first path: a ``thread:`` row of ``launch-deferred.json``."""
    since = (NOW - timedelta(hours=1)).isoformat()
    files = _files(
        launch_deferred={"thread:p/T-a": {"cause": "git_sync", "since": since, "detail": "x"}}
    )
    (stop,) = standing.early_thread_stops(files, {}, scope=LoopScope((), ()), now=NOW)
    assert stop.notice_id.startswith("thread:p/T-a@deferred:")
    assert _row(stop)["next_who"] == _sole_wire(stop)


def test_a_machine_park_stop_carries_its_who() -> None:
    """early_thread_stops, second path: a machine park in ``head_skip.json`` on the same head."""
    files = StateFiles(
        quarantine={},
        retry_pending={},
        dirty_clones={},
        head_skip={
            "T-a": {"terminal_stop_reason": "stalled_to_human", "terminal_head_msg_id": "msg-9"}
        },
        inflight={},
    )
    heads = {
        "thread:p/T-a": {
            "last_msg_id": "msg-9",
            "posted_at": (NOW - timedelta(hours=1)).isoformat(),
            "group": "D",
            "next_token": "human",
        }
    }
    (stop,) = standing.early_thread_stops(files, heads, scope=LoopScope((), ()), now=NOW)
    assert stop.notice_id == "thread:p/T-a@park:msg-9"
    assert _row(stop)["next_who"] == _sole_wire(stop)
