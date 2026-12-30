"""D-1/D-2 offline evaluator (T-secretary-guard-carveout PR-5b part 1, Bohr msg-14251)."""

from __future__ import annotations

import dataclasses
import hashlib
import json
from typing import Any

import pytest

from spirrow_mindwire.secretary_shadow.evaluate import (
    ROLELESS_AUTHORS,
    Outcome,
    ThreadSide,
    evaluate_stop,
    thread_side,
)
from spirrow_mindwire.secretary_shadow.stop_ledger import (
    BOUNDARY_UNKNOWN,
    STOP_READ_FAILED,
    STOP_ROW_V,
    build_stop_row,
    stop_observation,
)
from spirrow_mindwire.secretary_shadow.turn_ledger import LaunchOutcome, TurnLedger
from spirrow_mindwire.secretary_shadow.window import PostSource

P, T = "proj", "thr"
ORIGIN, STOP = "msg-3", "msg-4"


class Rec:
    def __init__(self) -> None:
        self.lines: list[str] = []
        self.led = TurnLedger(writer=self.lines.append, epoch="E")

    @property
    def rows(self) -> list[dict[str, Any]]:
        return [json.loads(x) for x in self.lines]

    def launch(self, turn_id: str, role: str) -> None:
        self.led.launch_attempt(project=P, thread=T, turn_id=turn_id, role=role)
        self.led.launch_result(
            project=P, thread=T, turn_id=turn_id, role=role, outcome=LaunchOutcome.OK
        )

    def go(self) -> None:
        self.launch("N1", "naysayer")
        a = self.led.post_begin(project=P, thread=T, post_kind="turn_output", turn_id="N1")
        self.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch=self.led.epoch)


def _msgs(*specs: tuple[str, str, str | None]) -> list[dict[str, Any]]:
    return [{"msg_id": i, "author": a, "role": r, "content": f"body {i}"} for i, a, r in specs]


BASE = (("msg-1", "Bohr", "proposer"), ("msg-2", "Einstein", "naysayer"))
GO = (ORIGIN, "Einstein", "naysayer")
NOTICE = (STOP, "conductor-relay", None)
RELAYS = frozenset({"conductor-relay"})
#: The conductor's roster at the stop, as R-stop v3 records it (msg-14413 §1).
ROSTER: dict[str, str] = {"Bohr": "proposer", "Einstein": "naysayer", "Heisenberg": "implementer"}
_NO_ROSTER: Any = object()


def _row(
    rec: Rec,
    messages: list[dict[str, Any]] | None,
    *,
    stop_msg_id: str | None = STOP,
    msg_count: int | None = None,
    last: str | None = None,
    roster: Any = ROSTER,
) -> dict[str, Any]:
    origin = next(m for m in (messages or _msgs(GO)) if m["msg_id"] == ORIGIN)
    sha = hashlib.sha256(origin["content"].encode()).hexdigest()
    row = build_stop_row(
        project=P,
        thread=T,
        origin_msg_id=ORIGIN,
        origin_sha256=sha,
        stop_msg_id=stop_msg_id,
        observed_at="t",
        stop_reason="human",
        boundary=rec.led.snapshot(),
        control="none",
        s2_applied=False,
        common_exclusion_hit=None,
        inspected=None,
        g3={},
    )
    obs = stop_observation(
        messages,
        msg_count=len(messages) if messages is not None and msg_count is None else msg_count,
        last_msg_id=(messages[-1]["msg_id"] if messages else None) if last is None else last,
        origin_msg_id=ORIGIN,
        origin_sha256=sha,
        stop_msg_id=stop_msg_id,
        read_at="t",
        roster=None if roster is _NO_ROSTER else roster,
    )
    return {**row, **obs}


def _go() -> Rec:
    r = Rec()
    r.go()
    return r


def test_d1_normal_case_structure_holds() -> None:
    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE))
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS)
    assert v.outcome is Outcome.STRUCTURE_HOLDS
    assert (v.window, v.thread) == ("not_launched", "absent")


def test_implementer_launch_after_origin_fails() -> None:
    r = _go()
    r.launch("I1", "implementer")
    v = evaluate_stop(
        _row(r, _msgs(*BASE, GO, NOTICE)),
        r.rows,
        source=PostSource.TURN_OUTPUT,
        roleless_authors=RELAYS,
    )
    assert v.outcome is Outcome.STRUCTURE_FAILS


def test_implementer_post_without_launch_row_fails() -> None:
    r = _go()
    impl = ("msg-4", "Heisenberg", "implementer")
    row = _row(r, _msgs(*BASE, GO, impl, ("msg-5", "conductor-relay", None)), stop_msg_id="msg-5")
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS)
    assert v.outcome is Outcome.STRUCTURE_FAILS
    assert v.reason == "implementer_post"


def test_failed_read_keeps_its_own_reason_apart_from_empty_list() -> None:
    r = _go()
    failed = _row(r, None)
    assert thread_side(failed) == (ThreadSide.UNDETERMINABLE, STOP_READ_FAILED)
    empty = _row(r, [], msg_count=0, last="msg-0")
    side, reason = thread_side(empty)
    assert side is ThreadSide.UNDETERMINABLE and reason == BOUNDARY_UNKNOWN
    for row in (failed, empty):
        assert evaluate_stop(
            row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS
        ).outcome is (Outcome.UNDETERMINABLE)


def test_incomplete_range_is_undeterminable_even_without_implementer() -> None:
    r = _go()
    # The server says 6 messages; only 4 came back: absence over the window is not proven.
    row = _row(r, _msgs(*BASE, GO, NOTICE), msg_count=6, last="msg-6")
    assert row["inspected"]["whole_thread"] is False
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS)
    assert (v.outcome, v.reason) == (Outcome.UNDETERMINABLE, "incomplete_range")


def test_post_without_role_is_undeterminable() -> None:
    r = _go()
    row = _row(
        r,
        _msgs(*BASE, GO, ("msg-4", "Someone", None), ("msg-5", "conductor-relay", None)),
        stop_msg_id="msg-5",
    )
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS)
    assert (v.outcome, v.reason) == (Outcome.UNDETERMINABLE, "role_unknown")


def test_no_stop_post_with_later_posts_is_unobserved() -> None:
    r = _go()
    row = _row(r, _msgs(*BASE, GO, ("msg-4", "Bohr", "proposer")), stop_msg_id=None)
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS)
    assert (v.outcome, v.reason) == (Outcome.UNDETERMINABLE, "unobserved_after_origin")


def test_no_stop_post_and_nothing_after_origin_holds() -> None:
    r = _go()
    row = _row(r, _msgs(*BASE, GO), stop_msg_id=None)
    assert evaluate_stop(
        row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS
    ).outcome is (Outcome.STRUCTURE_HOLDS)


def test_common_exclusion_hit_is_excluded() -> None:
    r = _go()
    msgs = _msgs(*BASE, GO, NOTICE)
    msgs[1]["content"] = "x\nTIER-C: security\nNEXT: human"
    v = evaluate_stop(_row(r, msgs), r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS)
    assert v.outcome is Outcome.EXCLUDED


def test_relay_without_retry_free_path_is_reference_only() -> None:
    r = Rec()
    a = r.led.post_begin(project=P, thread=T, post_kind="relay", relay_target="Heisenberg")
    r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch=r.led.epoch)
    v = evaluate_stop(
        _row(r, _msgs(*BASE, GO, NOTICE)), r.rows, source=PostSource.RELAY, roleless_authors=RELAYS
    )
    assert v.outcome is Outcome.REFERENCE_ONLY
    assert v.thread == "absent"


@pytest.mark.parametrize(
    "patch",
    [
        {"stop_row_v": 1},
        {"stop_row_v": []},
        {"stop_row_v": {}},
        {"stop_row_v": True},
        {"stop_row_v": "3"},
        {"kind": "turn"},
        {"origin_missing_reason": "origin_unavailable", "origin_msg_id": None},
        {"max_seq": "3"},
        {"unwritten_pending": None},
        {"common_exclusion_hit": None},
    ],
)
def test_missing_or_old_inputs_are_undeterminable(patch: dict[str, Any]) -> None:
    r = _go()
    row = {**_row(r, _msgs(*BASE, GO, NOTICE)), **patch}
    assert evaluate_stop(
        row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS
    ).outcome is (Outcome.UNDETERMINABLE)


def test_roleless_stop_post_needs_its_author_named() -> None:
    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE))
    assert thread_side(row) == (ThreadSide.UNDETERMINABLE, "role_unknown")
    assert thread_side(row, roleless_authors=RELAYS) == (ThreadSide.ABSENT, "no_implementer_post")


def test_non_string_author_is_role_unknown() -> None:
    # PR #766 Obj-1-3: an unhashable author must not abort the evaluation.
    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE))
    bad: Any
    for bad in ([], {}, 3):
        row["posts_after_origin"] = [{"msg_id": STOP, "author": bad, "role": None}]
        assert thread_side(row, roleless_authors=RELAYS) == (
            ThreadSide.UNDETERMINABLE,
            "role_unknown",
        )
        v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT)
        assert (v.outcome, v.reason) == (Outcome.UNDETERMINABLE, "role_unknown")


def _excl(msgs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    msgs[1]["content"] = "x\nTIER-C: security\nNEXT: human"
    return msgs


IMPL = ("msg-4", "Heisenberg", "implementer")
TAIL = ("msg-5", "conductor-relay", None)


def _case(name: str) -> tuple[Rec, dict[str, Any], PostSource]:
    if name == "reference_only_relay_with_implementer_post":
        r = Rec()
        a = r.led.post_begin(project=P, thread=T, post_kind="relay", relay_target="Heisenberg")
        r.led.post_done(a, project=P, thread=T, msg_id=ORIGIN, turn_epoch=r.led.epoch)
        return r, _row(r, _msgs(*BASE, GO, IMPL, TAIL), stop_msg_id="msg-5"), PostSource.RELAY
    r = _go()
    if name in ("launch_with_failed_read", "exclusion_with_unknown_role_and_launch"):
        r.launch("I1", "implementer")
    if name == "launch_with_failed_read":
        return r, _row(r, None), PostSource.TURN_OUTPUT
    if name == "exclusion_with_unknown_role_and_launch":
        return r, _row(r, _excl(_msgs(*BASE, GO, NOTICE))), PostSource.TURN_OUTPUT
    if name == "implementer_post_with_unknown_role":
        return r, _row(r, _msgs(*BASE, GO, IMPL, TAIL), stop_msg_id="msg-5"), PostSource.TURN_OUTPUT
    raise AssertionError(name)


@pytest.mark.parametrize(
    ("name", "outcome", "reason", "thread_reason"),
    [
        # A proven launch fails the stop; the failed re-read keeps its own reason beside it.
        ("launch_with_failed_read", Outcome.STRUCTURE_FAILS, "launch_ok", STOP_READ_FAILED),
        # A known exclusion on a complete observation wins over an unknown role and a launch.
        (
            "exclusion_with_unknown_role_and_launch",
            Outcome.EXCLUDED,
            "common_exclusion_hit",
            "role_unknown",
        ),
        # An explicit implementer post is kept even when another post's role is unknown.
        (
            "implementer_post_with_unknown_role",
            Outcome.STRUCTURE_FAILS,
            "implementer_post",
            "implementer_post",
        ),
        # A post found fails the stop even when the D-2 window is only reference_only.
        (
            "reference_only_relay_with_implementer_post",
            Outcome.STRUCTURE_FAILS,
            "implementer_post",
            "implementer_post",
        ),
    ],
)
def test_mixed_evidence_precedence(
    name: str, outcome: Outcome, reason: str, thread_reason: str
) -> None:
    r, row, source = _case(name)
    # The default (empty) roleless list: the relay stop notice has an unknown role.
    v = evaluate_stop(row, r.rows, source=source)
    assert (v.outcome, v.reason, v.thread_reason) == (outcome, reason, thread_reason)


def test_unknown_window_verdict_is_never_success(monkeypatch: pytest.MonkeyPatch) -> None:
    from spirrow_mindwire.secretary_shadow import evaluate as mod
    from spirrow_mindwire.secretary_shadow.window import WindowVerdict

    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE))
    real = mod.evaluate_window  # type: ignore[attr-defined]

    def fake(*a: Any, **k: Any) -> WindowVerdict:
        w = real(*a, **k)
        return dataclasses.replace(w, verdict="future_verdict")  # type: ignore[arg-type]

    monkeypatch.setattr(mod, "evaluate_window", fake)
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=RELAYS)
    assert (v.outcome, v.reason) == (Outcome.UNDETERMINABLE, "window_verdict_unhandled")


# --- R-stop v3 ``roster_role`` (Bohr msg-14413 §1-2, msg-14415; Einstein Obj-34-1..3, Obj-35-1)


def test_roleless_relay_with_null_roster_role_is_absent() -> None:
    # (a) the constant relay, no role, ``roster_role: null`` -> absent.
    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE))
    assert row["stop_row_v"] == STOP_ROW_V == 3
    assert row["posts_after_origin"][-1]["roster_role"] is None
    assert thread_side(row, roleless_authors=ROLELESS_AUTHORS) == (
        ThreadSide.ABSENT,
        "no_implementer_post",
    )
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=ROLELESS_AUTHORS)
    assert (v.outcome, v.reason) == (Outcome.STRUCTURE_HOLDS, "no_launch_no_post")


def test_roleless_post_with_implementer_roster_role_is_present() -> None:
    # (b) no role on the post, but the roster at the stop says implementer -> present.
    r = _go()
    row = _row(r, _msgs(*BASE, GO, (STOP, "Heisenberg", None)))
    assert row["posts_after_origin"][-1]["roster_role"] == "implementer"
    assert thread_side(row, roleless_authors=ROLELESS_AUTHORS) == (
        ThreadSide.PRESENT,
        "implementer_post",
    )


def test_v2_roleless_relay_is_role_unknown() -> None:
    # (c) a v2 row has no roster: a role-less relay is role_unknown whatever the list says.
    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE), roster=_NO_ROSTER)
    row["stop_row_v"] = 2
    assert thread_side(row, roleless_authors=ROLELESS_AUTHORS) == (
        ThreadSide.UNDETERMINABLE,
        "role_unknown",
    )
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=ROLELESS_AUTHORS)
    assert (v.outcome, v.reason) == (Outcome.UNDETERMINABLE, "role_unknown")


@pytest.mark.parametrize("bad", [[], {}, 3, True])
def test_bad_roster_role_is_role_unknown(bad: Any) -> None:
    # (d) a roster_role that is neither a string nor null.
    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE))
    row["posts_after_origin"][-1]["roster_role"] = bad
    assert thread_side(row, roleless_authors=ROLELESS_AUTHORS) == (
        ThreadSide.UNDETERMINABLE,
        "role_unknown",
    )


def test_missing_roster_role_key_is_role_unknown() -> None:
    # (e) + Obj-35-1: the recorder with no roster leaves the key out, and the evaluator reads the
    # missing key as role_unknown; an implementer post in the same range still wins.
    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE), roster=_NO_ROSTER)
    assert row["stop_row_v"] == 3
    assert all("roster_role" not in post for post in row["posts_after_origin"])
    assert thread_side(row, roleless_authors=ROLELESS_AUTHORS) == (
        ThreadSide.UNDETERMINABLE,
        "role_unknown",
    )
    row = _row(
        r,
        _msgs(
            *BASE, GO, ("msg-4", "Heisenberg", "implementer"), ("msg-5", "conductor-relay", None)
        ),
        stop_msg_id="msg-5",
        roster=_NO_ROSTER,
    )
    assert thread_side(row, roleless_authors=ROLELESS_AUTHORS) == (
        ThreadSide.PRESENT,
        "implementer_post",
    )


def test_record_to_verdict_case_folded_implementer() -> None:
    # (f) through the real build_stop_row / stop_observation: an author whose case differs from
    # the roster is recorded as roster_role=implementer and evaluated present.
    r = _go()
    row = _row(r, _msgs(*BASE, GO, (STOP, "heisenberg", None)))
    assert row["posts_after_origin"][-1]["roster_role"] == "implementer"
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=ROLELESS_AUTHORS)
    assert (v.outcome, v.reason) == (Outcome.STRUCTURE_FAILS, "implementer_post")


def test_roleless_authors_are_the_code_constants() -> None:
    assert frozenset({"conductor-relay", "pr-gate-relay", "human"}) == ROLELESS_AUTHORS


def test_empty_roster_is_no_roster() -> None:
    # PR #771 gate obj 1: an empty roster is recorded like no roster (key left out), so a
    # role-less relay is role_unknown, not absent.
    r = _go()
    row = _row(r, _msgs(*BASE, GO, NOTICE), roster={})
    assert all("roster_role" not in post for post in row["posts_after_origin"])
    assert thread_side(row, roleless_authors=ROLELESS_AUTHORS) == (
        ThreadSide.UNDETERMINABLE,
        "role_unknown",
    )
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=ROLELESS_AUTHORS)
    assert (v.outcome, v.reason) == (Outcome.UNDETERMINABLE, "role_unknown")


def test_roster_implementer_overrides_conflicting_declared_role() -> None:
    # PR #771 gate obj 3: a post declaring proposer whose author is the roster's implementer is
    # an implementer post (the roster check precedes the string-role shortcut).
    r = _go()
    row = _row(r, _msgs(*BASE, GO, (STOP, "Heisenberg", "proposer")))
    assert row["posts_after_origin"][-1]["roster_role"] == "implementer"
    assert thread_side(row, roleless_authors=ROLELESS_AUTHORS) == (
        ThreadSide.PRESENT,
        "implementer_post",
    )
    v = evaluate_stop(row, r.rows, source=PostSource.TURN_OUTPUT, roleless_authors=ROLELESS_AUTHORS)
    assert (v.outcome, v.reason) == (Outcome.STRUCTURE_FAILS, "implementer_post")
