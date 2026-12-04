"""Boundary 5: the ``NEXT: none`` cutoff (``handoff.NONE_MALFORMED_AFTER``).

T-done-disposition-auto-close, Bohr msg-8455 §3 / msg-8556 §3. The rule: with a cutoff set, a
legacy ``NEXT: none`` (with or without the old ``STOP:`` line above it) posted at or after the
cutoff -- or at an unknown time, or at a time with no timezone -- is MALFORMED
(``legacy_none_after_cutoff``) and stops with the notice; one posted before it is read as it always
was. The new forms and every other ``NEXT:`` token are not affected.

5-A shipped the rule with no cutoff; 5-B (Bohr msg-9235 §3) set the constant. Three groups of
cells: the SHIPPED value, read through the constant exactly as production reads it
(``test_the_shipped_cutoff_*``); the rule at a test-local cutoff, through the explicit argument or
the ``cut`` fixture; and the no-cutoff column (``no_cutoff`` fixture: the constant set to
``None`` by name, the pre-5-B state that a revert of 5-B returns to).
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest
from legacy_none_time import PRE_CUTOFF, PRE_CUTOFF_STAMP
from test_conductor_core import _FakeChatroomMcp, _ScriptedDispatcher
from test_decider_step2 import _conductor_with
from test_stop_disposition_slice3 import _ROSTER, _Gh, _TickMcp
from test_terminal_forms import _matrix_bodies

from spirrow_mindwire.conductor import handoff as handoff_mod
from spirrow_mindwire.conductor.core import StopReason
from spirrow_mindwire.conductor.disposition import body_disposition, stop_line_of
from spirrow_mindwire.conductor.handoff import (
    HandoffKind,
    MalformedHandoff,
    StopStatus,
    malformed_notice,
    none_refused_after_cutoff,
    posted_at_of,
    resolve_handoff,
)
from spirrow_mindwire.conductor.head_skip import (
    CACHED_TOKEN_POSTED_AT,
    Decision,
    decide,
    parse_head_token,
    stage1_skips,
)
from spirrow_mindwire.park_wake.runner import run_tick
from spirrow_mindwire.pr_event_advance.auto_gate.decide import AutoGateNoop, tail_decision
from spirrow_mindwire.pr_event_advance.decide import Post
from spirrow_mindwire.tail_cache import SCHEMA_VERSION, CachedTail


@pytest.fixture(autouse=True)
def _pre_operator_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """These tests pin the reading of ``NEXT: operator`` from before the operator cutoff (PR-3,
    Bohr msg-10484). Unset the cutoff so they keep pinning it; a test that exercises the cutoff
    sets it by name, and the shipped value is pinned by
    ``tests/test_retire_operator_pr1.py::test_the_operator_cutoff_is_set``."""
    monkeypatch.setattr(handoff_mod, "OPERATOR_MALFORMED_AFTER", None)


CUTOFF = datetime(2026, 11, 12, 0, 0, tzinfo=UTC)
BEFORE = CUTOFF - timedelta(seconds=1)
AFTER = CUTOFF + timedelta(hours=1)
NAIVE = datetime(2026, 11, 13, 0, 0)  # the timezone-less cell

BARE_NONE = "x\n\nNEXT: none"
STOP_NONE = "x\n\nSTOP: done\nNEXT: none"
# The retired legacy park line (no longer read: MALFORMED). Still a ``NEXT: none`` body, so the
# cutoff refuses it like the other two.
BLOCKED_NONE = "x\n\nSTOP: blocked-on pr:a/b#1 wake:Bohr\nNEXT: none"
LEGACY_BODIES = [BARE_NONE, STOP_NONE, BLOCKED_NONE]

# (cell id, posted_at, refused?) with the cutoff set.
TIME_CELLS = [
    ("before", BEFORE, False),
    ("exactly", CUTOFF, True),
    ("after", AFTER, True),
    ("unknown", None, True),
    ("naive", NAIVE, True),
]

# Heads whose NEXT token is not ``none``: the readers that do not pass ``posted_at`` look only
# at these kinds (ROLE / HUMAN / operator / PR_REVIEW), so they must not move.
OTHER_BODIES = [
    "x\n\nNEXT: Bohr",
    "x\n\nNEXT: human",
    "x\n\nTIER-C: scope\nNEXT: human",
    "x\nOPERATOR-TASK: restart the web service\nTIER-C-CHECK: none\nNEXT: operator",
    "x\n\nNEXT: operator",
    "x\n\nNEXT: pr-review SpirrowGames/spirrow-mindwire#1",
    "x\n\nNEXT: Nobody",
    "x\n\nno handoff",
]


SHIPPED = datetime(2026, 11, 18, 0, 0, tzinfo=UTC)

# (cell id, posted_at, refused?) around the SHIPPED value. No argument, no monkeypatch.
SHIPPED_CELLS = [
    ("before", SHIPPED - timedelta(seconds=1), False),
    ("exactly", SHIPPED, True),
    ("after", SHIPPED + timedelta(hours=1), True),
    ("unknown", None, True),
    ("naive", datetime(2026, 11, 1, 0, 0), True),  # no timezone: unknown, whatever it says
]


def test_the_shipped_cutoff_value() -> None:
    """5-B (msg-9235 §3-1): the instant, and that it carries a timezone.

    A timezone-less cutoff would raise on the first comparison with a real ``posted_at``; a
    non-UTC one would still compare correctly, but the constant is written in UTC so that it
    reads the same in a log line and in the source.
    """
    assert handoff_mod.NONE_MALFORMED_AFTER == SHIPPED
    assert handoff_mod.NONE_MALFORMED_AFTER is not None
    assert handoff_mod.NONE_MALFORMED_AFTER.utcoffset() == timedelta(0)


def test_the_shared_pre_cutoff_time_is_before_the_shipped_cutoff() -> None:
    """``legacy_none_time.PRE_CUTOFF`` is what the tests of the legacy reading pass as the posting
    time; they only read history while it is before the cutoff. The string form is the same
    instant."""
    assert PRE_CUTOFF < SHIPPED
    assert posted_at_of({"timestamp": PRE_CUTOFF_STAMP}) == PRE_CUTOFF


@pytest.mark.parametrize("body", LEGACY_BODIES)
@pytest.mark.parametrize(("cell", "posted_at", "refused"), SHIPPED_CELLS)
def test_the_shipped_cutoff_is_what_the_readers_apply(
    body: str, cell: str, posted_at: datetime | None, refused: bool
) -> None:
    """Before / exactly / after / no time, through the constant as shipped (msg-9235 §3-4)."""
    got = resolve_handoff(body, _ROSTER, posted_at=posted_at)
    if refused:
        assert got.kind is HandoffKind.ABSENT, cell
        assert got.malformed is MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF
        assert got.stop_line is None
    else:
        assert got.kind is HandoffKind.NONE, cell
        assert got.malformed is None
    assert none_refused_after_cutoff(body, posted_at=posted_at) is refused
    assert (parse_head_token(body, posted_at=posted_at) == "") is refused
    assert stage1_skips(body, posted_at=posted_at) is not refused
    assert (stop_line_of(body, _ROSTER, posted_at=posted_at) is None) is refused


def test_the_shipped_cutoff_leaves_the_new_forms_and_other_tokens() -> None:
    after = SHIPPED + timedelta(hours=1)
    assert body_disposition("x\n\nSTOP: done", _ROSTER, posted_at=after) == {"kind": "done"}
    assert parse_head_token("x\n\nSTOP: done", posted_at=after) == "none"
    for body in OTHER_BODIES:
        assert not none_refused_after_cutoff(body, posted_at=after)
        assert not none_refused_after_cutoff(body, posted_at=None)


@pytest.fixture
def no_cutoff(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pre-5-B column: no cutoff at all (the constant ``None``), so no reader changes."""
    monkeypatch.setattr(handoff_mod, "NONE_MALFORMED_AFTER", None)


@pytest.mark.usefixtures("no_cutoff")
@pytest.mark.parametrize("body", LEGACY_BODIES + OTHER_BODIES)
@pytest.mark.parametrize("posted_at", [None, BEFORE, CUTOFF, AFTER, NAIVE])
def test_no_cutoff_changes_nothing(body: str, posted_at: datetime | None) -> None:
    baseline = resolve_handoff(body, _ROSTER)
    assert resolve_handoff(body, _ROSTER, posted_at=posted_at) == baseline
    assert not none_refused_after_cutoff(body, posted_at=posted_at)
    assert parse_head_token(body, posted_at=posted_at) == parse_head_token(body)
    assert stage1_skips(body, posted_at=posted_at) is stage1_skips(body)


@pytest.mark.usefixtures("no_cutoff")
@pytest.mark.parametrize("body", LEGACY_BODIES)
@pytest.mark.parametrize(("cell", "posted_at", "refused"), TIME_CELLS)
def test_legacy_none_with_a_cutoff(
    body: str, cell: str, posted_at: datetime | None, refused: bool
) -> None:
    # ``no_cutoff`` only makes the time-less baseline below the legacy reading; the cutoff under
    # test is the explicit argument.
    got = resolve_handoff(body, _ROSTER, posted_at=posted_at, none_malformed_after=CUTOFF)
    if refused:
        assert got.kind is HandoffKind.ABSENT, cell
        assert got.malformed is MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF
        assert got.stop_line is None
    else:
        assert got == resolve_handoff(body, _ROSTER), cell
        assert got.kind is HandoffKind.NONE
    # The roster-free reading agrees with the roster's.
    assert (
        none_refused_after_cutoff(body, posted_at=posted_at, none_malformed_after=CUTOFF) is refused
    )


def test_a_field_none_is_the_legacy_none_too() -> None:
    # ``next_participant: none`` resolves to the same legacy NONE; the cutoff retires it as well.
    for body in ("x\n\nno handoff", BARE_NONE):
        got = resolve_handoff(
            body, _ROSTER, next_participant="none", posted_at=AFTER, none_malformed_after=CUTOFF
        )
        assert got.malformed is MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF


def test_a_non_utc_offset_is_compared_as_an_instant() -> None:
    jst = timezone(timedelta(hours=9))
    just_before = (CUTOFF - timedelta(seconds=1)).astimezone(jst)
    assert not none_refused_after_cutoff(
        BARE_NONE, posted_at=just_before, none_malformed_after=CUTOFF
    )
    assert none_refused_after_cutoff(
        BARE_NONE, posted_at=CUTOFF.astimezone(jst), none_malformed_after=CUTOFF
    )


@pytest.mark.parametrize("body", OTHER_BODIES)
@pytest.mark.parametrize(("cell", "posted_at", "refused"), TIME_CELLS)
def test_other_tokens_are_not_affected(
    body: str, cell: str, posted_at: datetime | None, refused: bool
) -> None:
    """The readers that do not pass ``posted_at`` (head_skip's operator check, the operator
    lane, parked_lane, design_conditions, stall_ledger's operator row, 1c's manual-fire check,
    the gate-only slice) read only these kinds. None of them moves under a cutoff."""
    del cell, refused
    with_cutoff = resolve_handoff(body, _ROSTER, posted_at=posted_at, none_malformed_after=CUTOFF)
    assert with_cutoff == resolve_handoff(body, _ROSTER)
    assert resolve_handoff(
        body, {}, posted_at=posted_at, none_malformed_after=CUTOFF
    ) == resolve_handoff(body, {})


@pytest.mark.parametrize(("cell", "body"), _matrix_bodies())
def test_the_new_forms_are_not_affected(cell: str, body: str) -> None:
    # Every cell of the #531 terminal-form matrix, with and without a field, at an unknown time.
    for field in (None, "Einstein"):
        got = resolve_handoff(body, _ROSTER, next_participant=field, none_malformed_after=CUTOFF)
        assert got == resolve_handoff(body, _ROSTER, next_participant=field), cell
        assert got.malformed is not MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF
    assert not none_refused_after_cutoff(body, posted_at=None, none_malformed_after=CUTOFF)


def test_posted_at_of() -> None:
    assert posted_at_of({"timestamp": "2026-11-08T22:30:41.569592Z"}) == datetime(
        2026, 11, 8, 22, 30, 41, 569592, tzinfo=UTC
    )
    assert posted_at_of({"timestamp": "2026-11-08T22:30:41+09:00"}) is not None
    assert posted_at_of({"timestamp": "2026-11-08T22:30:41"}) is None  # no timezone
    assert posted_at_of({"timestamp": "garbage"}) is None
    assert posted_at_of({"timestamp": ""}) is None
    assert posted_at_of({}) is None
    assert posted_at_of({"timestamp": AFTER}) == AFTER
    assert posted_at_of({"timestamp": NAIVE}) is None


# ----------------------------------------------------------------------------- readers, cut on


@pytest.fixture
def cut(monkeypatch: pytest.MonkeyPatch) -> None:
    """The 5-B state: the constant set (readers that take no explicit cutoff argument)."""
    monkeypatch.setattr(handoff_mod, "NONE_MALFORMED_AFTER", CUTOFF)


@pytest.mark.usefixtures("cut")
@pytest.mark.parametrize("body", LEGACY_BODIES)
def test_head_skip_launches_a_refused_legacy_none(body: str) -> None:
    now = AFTER + timedelta(minutes=5)
    assert parse_head_token(body, posted_at=AFTER) == ""
    assert not stage1_skips(body, posted_at=AFTER)
    verdict = decide(
        now=now,
        head_msg_id="msg-9",
        head_body=body,
        control_state="run",
        record=None,
        posted_at=AFTER,
    )
    assert verdict.decision is Decision.LAUNCH
    # Before the cutoff it still parks on the stop token, as today.
    assert parse_head_token(body, posted_at=BEFORE) == "none"
    before = decide(
        now=now,
        head_msg_id="msg-9",
        head_body=body,
        control_state="run",
        record=None,
        posted_at=BEFORE,
    )
    assert before.decision is Decision.SKIP and before.reason == "stop-token"


@pytest.mark.usefixtures("cut")
def test_a_cached_token_is_not_cut_twice() -> None:
    # A cached ``none`` (a pre-cutoff legacy settle, or an accepted STOP: done) replays as
    # ``NEXT: none`` with no time of its own; it must keep parking. A refused head is cached as
    # ``""`` and replays UNRESOLVED.
    assert stage1_skips("NEXT: none", posted_at=CACHED_TOKEN_POSTED_AT)
    assert parse_head_token("NEXT: ", posted_at=CACHED_TOKEN_POSTED_AT) == ""
    assert parse_head_token("x\n\nSTOP: done", posted_at=AFTER) == "none"


@pytest.mark.anyio
@pytest.mark.usefixtures("cut")
@pytest.mark.parametrize("body", LEGACY_BODIES)
async def test_the_conductor_posts_the_notice(monkeypatch: pytest.MonkeyPatch, body: str) -> None:
    # The fake chatroom stamps every message 2026-06-07; put the cutoff before it.
    monkeypatch.setattr(handoff_mod, "NONE_MALFORMED_AFTER", datetime(2026, 6, 1, tzinfo=UTC))
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content=body)
    disp = _ScriptedDispatcher(mcp, {})
    outcome = await _conductor_with(mcp, disp, None).run()
    assert disp.spawns == []
    assert outcome.stop_reason is StopReason.MALFORMED_HANDOFF
    notice = malformed_notice(MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF)
    assert [p["content"] for p in mcp.posts] == [notice]
    # The notice names the two new forms and NEXT: human, and the sweep parks on it.
    assert "STOP: done" in notice and "BLOCKED-ON" in notice and "NEXT: human" in notice
    assert stage1_skips(notice, posted_at=AFTER)


@pytest.mark.anyio
@pytest.mark.usefixtures("cut")
async def test_the_conductor_settles_a_pre_cutoff_head(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(handoff_mod, "NONE_MALFORMED_AFTER", datetime(2026, 7, 1, tzinfo=UTC))
    mcp = _FakeChatroomMcp()
    mcp.seed(author="Bohr", content=STOP_NONE)
    disp = _ScriptedDispatcher(mcp, {})
    outcome = await _conductor_with(mcp, disp, None).run()
    assert outcome.stop_reason is StopReason.SETTLED
    assert mcp.posts == []


@pytest.mark.usefixtures("cut")
def test_1c_does_not_fire_on_a_refused_legacy_none() -> None:
    def gate(posted_at: datetime | None) -> object:
        return tail_decision(BARE_NONE, repo="a/b", number=1, roster=_ROSTER, posted_at=posted_at)

    assert gate(AFTER) is AutoGateNoop.QUEUED_BEHIND
    assert gate(None) is AutoGateNoop.QUEUED_BEHIND
    assert isinstance(gate(BEFORE), Post)


@pytest.mark.usefixtures("cut")
def test_the_gateway_sends_no_disposition_for_a_refused_legacy_none() -> None:
    assert body_disposition(STOP_NONE, _ROSTER, posted_at=BEFORE) == {"kind": "done"}
    assert body_disposition(STOP_NONE, _ROSTER, posted_at=AFTER) is None
    # The new form is untouched.
    assert body_disposition("x\n\nSTOP: done", _ROSTER, posted_at=AFTER) == {"kind": "done"}


@pytest.mark.usefixtures("cut")
def test_stop_line_of_keeps_history() -> None:
    stop = stop_line_of(STOP_NONE, _ROSTER, posted_at=BEFORE)
    assert stop is not None and stop.status is StopStatus.DONE
    assert stop_line_of(STOP_NONE, _ROSTER, posted_at=AFTER) is None
    # The legacy park line is no longer read, even on a pre-cutoff head (T-unified-stop-watchdog
    # PR-3): it is MALFORMED, never BLOCKED_ON.
    stop = stop_line_of(BLOCKED_NONE, _ROSTER, posted_at=BEFORE)
    assert stop is not None and stop.status is StopStatus.MALFORMED
    assert stop_line_of(BLOCKED_NONE, _ROSTER, posted_at=AFTER) is None


@pytest.mark.anyio
@pytest.mark.usefixtures("cut")
async def test_park_wake_reads_the_tail_timestamp() -> None:
    # A pre-cutoff legacy ``STOP: done`` + ``NEXT: none`` is still classified done; a post-cutoff
    # one is neither classified nor answered by the tick (head_skip LAUNCHes it and the conductor
    # posts the notice: said once).
    for stamp, read in (("2026-11-11T00:00:00Z", True), ("2026-11-12T01:00:00Z", False)):
        tick = _TickMcp()
        tick.thread("p", "T-x", content=STOP_NONE)
        tick.threads[("p", "T-x")]["messages"][0]["timestamp"] = stamp
        report = (await run_tick(mcp=tick, gh=_Gh({}), project="p", roster=_ROSTER)).as_dict()
        assert (report["counts"]["done"] == 1) is read, stamp
        assert report["notices"] == [] and report["woken"] == []
        if not read:
            assert sum(report["counts"].values()) == 0
            assert tick.posts == []


def test_the_tail_cache_carries_the_timestamp() -> None:
    assert SCHEMA_VERSION == 2
    tail = CachedTail.from_message(
        {"msg_id": "m1", "author": "a", "content": "c", "timestamp": "2026-11-08T22:30:41Z"}
    )
    assert posted_at_of(tail.as_message()) == datetime(2026, 11, 8, 22, 30, 41, tzinfo=UTC)
    assert CachedTail.from_message(tail.as_message()) == tail


def test_the_tail_cache_keeps_a_datetime_timestamp() -> None:
    """PR-gate on #548: a datetime ``timestamp`` is kept, not dropped to "after the cutoff"."""
    stamp = datetime(2026, 11, 8, 22, 30, 41, tzinfo=UTC)
    tail = CachedTail.from_message(
        {"msg_id": "m1", "author": "a", "content": "c", "timestamp": stamp}
    )
    assert tail.timestamp is not None
    assert posted_at_of(tail.as_message()) == stamp
    assert CachedTail.from_message(tail.as_message()) == tail
    naive = CachedTail.from_message(
        {"msg_id": "m1", "author": "a", "content": "c", "timestamp": NAIVE}
    )
    assert posted_at_of(naive.as_message()) is None  # no timezone stays unknown, as posted_at_of
