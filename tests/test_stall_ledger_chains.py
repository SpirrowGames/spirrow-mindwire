# ruff: noqa: RUF001  (the board text is Japanese, full-width brackets and colon verbatim)
"""A wait sits under the row it waits on, on the board only (item 1, PR-B).

Design: chatroom ``spirrow-mindwire/T-stall-ledger-shows-symptoms-not-roots`` -- Bohr msg-12957
(v3, PR-B), the five-row table of Einstein's go msg-12958, Bohr msg-15061 (develop additions) and
Einstein's go msg-15062 (advisories 1-3). The stops, their notices and notice ids are untouched.
"""

from __future__ import annotations

import copy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from spirrow_mindwire.stall_ledger.board import (
    CYCLE_ACTION,
    CYCLE_REASON,
    board_rows,
    payload,
)
from spirrow_mindwire.stall_ledger.chains import fold, wait_target, waiting_suffix
from spirrow_mindwire.stall_ledger.notify import NoticeState, OpenStop, apply_delivered, plan
from spirrow_mindwire.stall_ledger.playbook import PR_HELD, Who

T0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
P = "p"


def _t(name: str) -> str:
    return f"thread:{P}/T-{name}"


def _stop(unit: str, day: int, causes: tuple[str, ...], who: Who | None = None) -> OpenStop:
    return OpenStop(
        notice_id=f"{unit}@{day}",
        unit=unit,
        since=T0 + timedelta(days=day),
        next_token=None,
        reason=f"reason of {unit}",
        next_action=f"action of {unit}",
        causes=causes,
        next_who=who,
    )


def expired(name: str, day: int = 0, who: Who | None = None) -> OpenStop:
    return _stop(_t(name), day, ("blocked_on_expired",), who)


def other(name: str, day: int = 0, who: Who | None = None) -> OpenStop:
    return _stop(_t(name), day, ("quarantined",), who)


def held(n: int, day: int = 0) -> OpenStop:
    return _stop(f"pr:o/r#{n}", day, (PR_HELD,))


def waits(**edges: str) -> dict[str, Any]:
    """``A="thread T-B"`` -> the cached head of thread A is ``BLOCKED-ON: thread T-B``."""
    return {
        _t(name): {"group": "D", "detail": "blocked_on", "trigger": trigger}
        for name, trigger in edges.items()
    }


def units(rows: list[dict[str, Any]]) -> list[str]:
    return [r["unit"] for r in rows]


# ─── msg-12958: the five-row table ────────────────────────────────────────────────────────


def test_quarantined_root_two_hops_away() -> None:
    # A(expired) -> B(not yet expired: no stop) -> C(quarantined): A sits under C, via B.
    stops = [expired("A", 0), other("C", 3)]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-B", B="thread T-C"))
    assert units(rows) == [_t("C")]
    assert rows[0]["reason"] == "reason of thread:p/T-C／これを待っている 1 本：p/T-A（p/T-B 経由）"


def test_wait_into_nothing_keeps_a() -> None:
    # A(expired) -> B(no stop) -> C(no stop, no wait): A stays.
    stops = [expired("A")]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-B", B="thread T-C"))
    assert units(rows) == [_t("A")]
    assert rows[0]["reason"] == "reason of thread:p/T-A"


def test_deepest_stop_on_the_way_is_the_root() -> None:
    # A(expired) -> B(expired) -> C(no stop): A sits under B.
    stops = [expired("A", 0), expired("B", 1)]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-B", B="thread T-C"))
    assert units(rows) == [_t("B")]
    assert rows[0]["reason"].endswith("／これを待っている 1 本：p/T-A")


def test_two_cycle_is_one_row_with_a_since() -> None:
    # A(expired) -> B(no stop) -> A: one cycle row, since = A's.
    stops = [expired("A", 2)]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-B", B="thread T-A"))
    assert units(rows) == [f"cycle:{_t('A')}"]
    assert rows[0]["since"] == "2026-12-03T00:00:00Z"
    assert rows[0]["reason"] == f"{CYCLE_REASON}: p/T-A → p/T-B → p/T-A"
    assert rows[0]["next_action"] == CYCLE_ACTION


def test_inflow_into_a_stopless_cycle_keeps_a() -> None:
    # A(expired) -> B -> C -> B, B and C with no stop: A stays, no cycle row (msg-15062 adv. 1).
    stops = [expired("A")]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-B", B="thread T-C", C="thread T-B"))
    assert units(rows) == [_t("A")]


# ─── msg-15061: the acceptance cases ──────────────────────────────────────────────────────


def test_short_and_long_thread_forms_both_resolve() -> None:
    heads = {**waits(A="thread T-x"), **waits(B="q/T-y")}
    heads[_t("B")]["trigger"] = "thread q/T-y"
    assert wait_target(_t("A"), heads) == "thread:p/T-x"
    assert wait_target(_t("B"), heads) == "thread:q/T-y"


def test_unfollowed_arms_and_bad_heads_are_no_wait() -> None:
    heads = waits(A="deploy req-1", B="queue-empty p", C="pr o/r#7", D="thread")
    heads[_t("E")] = {"group": "D", "detail": "next_human", "trigger": "thread T-x"}
    assert wait_target(_t("A"), heads) is None
    assert wait_target(_t("B"), heads) is None
    assert wait_target(_t("C"), heads) == "pr:o/r#7"
    assert wait_target(_t("D"), heads) is None
    assert wait_target(_t("E"), heads) is None
    assert wait_target("pr:o/r#7", heads) is None


def test_twelve_hop_chain_folds_every_stop_under_the_root() -> None:
    names = [f"N{i:02d}" for i in range(12)]
    edges = {names[i]: f"thread T-{names[i + 1]}" for i in range(11)}
    stops = [expired(n, i) for i, n in enumerate(names[:-1])] + [other(names[-1], 11)]
    rows = board_rows(stops, now=NOW, heads=waits(**edges))
    assert units(rows) == [_t("N11")]
    assert "これを待っている 11 本" in rows[0]["reason"]
    assert rows[0]["reason"].endswith(" ほか")


def test_twelve_vertex_cycle_has_one_id_and_since_from_any_start() -> None:
    names = [f"C{i:02d}" for i in range(12)]
    edges = {names[i]: f"thread T-{names[(i + 1) % 12]}" for i in range(12)}
    stops = [expired(n, (i * 5) % 12 + 1) for i, n in enumerate(names) if i % 3 == 0]
    expected_since = min(s.since for s in stops)
    for shift in range(len(stops)):
        rotated = stops[shift:] + stops[:shift]
        rows = board_rows(rotated, now=NOW, heads=waits(**edges))
        assert units(rows) == [f"cycle:{_t('C00')}"]
        assert rows[0]["since"] == expected_since.strftime("%Y-%m-%dT%H:%M:%SZ")


def test_inflow_into_a_cycle_sits_under_the_cycle() -> None:
    # D -> A -> B -> A: D sits under the cycle row, the cycle row sits where its earliest stop was.
    stops = [other("Z", 0), expired("D", 1), expired("B", 2), expired("A", 3)]
    heads = waits(D="thread T-A", A="thread T-B", B="thread T-A")
    rows = board_rows(stops, now=NOW, heads=heads)
    assert units(rows) == [_t("Z"), f"cycle:{_t('A')}"]
    assert rows[1]["since"] == "2026-12-03T00:00:00Z"
    assert rows[1]["reason"].endswith("／これを待っている 1 本：p/T-D")
    # The same from a different starting order.
    again = board_rows(list(reversed(stops)), now=NOW, heads=heads)
    assert sorted(units(again)) == sorted(units(rows))
    cycle_row = next(r for r in again if r["unit"].startswith("cycle:"))
    assert cycle_row["since"] == rows[1]["since"]


def test_wait_on_a_quarantine_unit() -> None:
    # A -> B -> C(quarantined): C is the root, as in the table's first row.
    stops = [expired("A"), expired("B", 1), other("C", 2)]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-B", B="thread T-C"))
    assert units(rows) == [_t("C")]
    assert rows[0]["reason"].endswith("／これを待っている 2 本：p/T-A（p/T-B 経由）, p/T-B")


def test_target_with_no_stop_and_no_cached_head_keeps_a() -> None:
    # B's head is not in the cache: B is no wait, has no stop, so A stays.
    stops = [expired("A")]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-B"))
    assert units(rows) == [_t("A")]


def test_no_heads_folds_nothing() -> None:
    stops = [expired("A"), other("B", 1)]
    assert units(board_rows(stops, now=NOW)) == [_t("A"), _t("B")]
    assert units(board_rows(stops, now=NOW, heads={})) == [_t("A"), _t("B")]


def test_names_stop_at_five() -> None:
    from spirrow_mindwire.stall_ledger.chains import Waiter

    six = [Waiter(_t(f"W{i}")) for i in range(6)]
    assert (
        waiting_suffix(six)
        == "／これを待っている 6 本：p/T-W0, p/T-W1, p/T-W2, p/T-W3, p/T-W4 ほか"
    )
    assert waiting_suffix(six[:5]).endswith("p/T-W4")
    assert waiting_suffix([]) == ""


# ─── develop additions (msg-15061) ────────────────────────────────────────────────────────


def test_wait_on_a_held_pr_sits_under_the_bundle() -> None:
    stops = [expired("A", 0), held(688, 1), held(697, 2)]
    rows = board_rows(stops, now=NOW, heads=waits(A="pr o/r#688"))
    assert units(rows) == ["pr-held:o/r"]
    assert rows[0]["reason"].endswith("／これを待っている 1 本：p/T-A")


def test_waits_on_two_held_prs_both_stay_on_the_bundle() -> None:
    # msg-15062 advisory 2: #688 and #697 each have their own waiter; neither overwrites the
    # other, and the anchor (#697, earlier) is not the PR A waits on.
    stops = [held(688, 3), expired("A", 0), expired("B", 1), held(697, 2)]
    heads = waits(A="pr o/r#688", B="pr o/r#697")
    rows = board_rows(stops, now=NOW, heads=heads)
    assert units(rows) == ["pr-held:o/r"]
    assert rows[0]["since"] == "2026-12-03T00:00:00Z"
    assert rows[0]["reason"].endswith("／これを待っている 2 本：p/T-A, p/T-B")


def test_same_waiter_counts_once_on_the_bundle() -> None:
    # PR #784 round-1 Obj-2: a repeated waiter stop is attached once by ``fold``, and the
    # rendered bundle counts and names it once.
    a = expired("A", 1)
    stops = [held(688), a, held(697, 2), replace(a, notice_id="dup")]
    heads = waits(A="pr o/r#688")
    folding = fold(stops, heads)
    assert [w.unit for w in folding.waiters["pr:o/r#688"]] == [_t("A")]
    rows = board_rows(stops, now=NOW, heads=heads)
    assert units(rows) == ["pr-held:o/r"]
    assert rows[0]["reason"].endswith("／これを待っている 1 本：p/T-A")
    assert rows[0]["reason"].count("p/T-A") == 1


def test_repeated_held_target_counts_its_waiter_once() -> None:
    # PR #784 round-2 Obj-1: the held PR appears twice as a stop; its one waiter is still
    # counted and named once on the bundle.
    pr = held(688)
    stops = [pr, expired("A", 1), replace(pr, notice_id="dup")]
    rows = board_rows(stops, now=NOW, heads=waits(A="pr o/r#688"))
    assert units(rows) == ["pr-held:o/r"]
    assert rows[0]["reason"].endswith("／これを待っている 1 本：p/T-A")
    assert rows[0]["reason"].count("p/T-A") == 1


def test_bundle_waiters_in_board_order() -> None:
    # PR #784 round-1 Obj-1: A waits on #697 and B on #688; the bundle lists them in the order
    # the board met them (A, B), not member order (#688's B first).
    stops = [held(688), expired("A", 1), expired("B", 2), held(697, 3)]
    rows = board_rows(stops, now=NOW, heads=waits(A="pr o/r#697", B="pr o/r#688"))
    assert units(rows) == ["pr-held:o/r"]
    assert rows[0]["reason"].endswith("／これを待っている 2 本：p/T-A, p/T-B")


def test_root_row_keeps_the_roots_mover() -> None:
    stops = [expired("A", 0, Who.TAKAHITO), other("C", 1, Who.DIRECT)]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-C"))
    assert rows[0]["next_who"] == Who.DIRECT.wire


@pytest.mark.parametrize(
    ("whos", "expected"),
    [
        ((Who.LOOP, Who.LOOP), Who.LOOP.wire),
        ((Who.LOOP, Who.TAKAHITO), None),
        ((Who.LOOP, None), None),
    ],
)
def test_cycle_row_mover_only_when_all_agree(
    whos: tuple[Who | None, Who | None], expected: str | None
) -> None:
    stops = [expired("A", 0, whos[0]), expired("B", 1, whos[1])]
    rows = board_rows(stops, now=NOW, heads=waits(A="thread T-B", B="thread T-A"))
    assert units(rows) == [f"cycle:{_t('A')}"]
    assert rows[0].get("next_who") == expected


def test_payload_passes_heads_through() -> None:
    stops = [expired("A"), other("C", 1)]
    body = payload(stops, {}, now=NOW, heads=waits(A="thread T-C"))
    assert [r["unit"] for r in body["stops"]] == [_t("C")]


# ─── notices are untouched (msg-15061, msg-15062 advisory 3) ──────────────────────────────


def test_folding_changes_no_notice_across_ticks() -> None:
    """Before, during and after a fold: same stop set and epochs, no tick crosses REMIND_EVERY.

    The notice plan never sees the board's folding; only the board rows change.
    """
    stops = [expired("A", 0), other("C", 1)]
    state = NoticeState()
    tick = NOW
    first = plan(stops, state=state, failing_sources={}, now=tick)
    apply_delivered(state, first, first.messages, stops=stops, failing_sources={}, now=tick)
    snapshot = copy.deepcopy(state.records)
    for heads in ({}, waits(A="thread T-C"), {}):
        tick += timedelta(minutes=15)  # one ledger tick, far inside REMIND_EVERY
        board_rows(stops, now=tick, heads=heads)
        step = plan(stops, state=state, failing_sources={}, now=tick)
        assert step.first == [] and step.reminders == [] and step.resolved == []
        assert step.messages == []
        apply_delivered(state, step, step.messages, stops=stops, failing_sources={}, now=tick)
        assert state.records == snapshot


def test_fold_does_not_touch_the_stops() -> None:
    stops = [expired("A"), other("C", 1)]
    before = [replace(s) for s in stops]
    board_rows(stops, now=NOW, heads=waits(A="thread T-C"))
    assert stops == before
