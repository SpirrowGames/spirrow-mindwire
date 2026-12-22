"""``mindwire turn-eligible`` and the shared head resolution it reuses.

T-conductor-passes-thread-to-session-tools: Bohr msg-12050 Obj-2-2, msg-12053 Obj-3-1 / 3-2 / 3-3,
msg-12055 Obj-4-1. Three layers:

* the helper (:func:`resolve_head_handoff`) -- asserted on the resolution itself (``kind`` /
  ``malformed``), because the cutoff pairs collapse to the same ``eligible=false``;
* the judgement (:func:`judge`) against a mocked ``chatroom_get_thread``;
* the CLI boundary (:func:`run`): one JSON object, exit 0 for both booleans, exit 1 on a failed
  read with nothing on stdout.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections.abc import Mapping
from types import SimpleNamespace
from typing import Any, cast

import pytest

from spirrow_mindwire import cli
from spirrow_mindwire import turn_eligible as te
from spirrow_mindwire.conductor.handoff import (
    HandoffKind,
    MalformedHandoff,
    resolve_handoff,
    resolve_head_handoff,
)
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.value_objects import Role

PROJECT = "spirrow-mindwire"
THREAD = "T-x"
ROSTER: dict[str, Role] = {
    "Bohr": Role.PROPOSER,
    "Heisenberg": Role.IMPLEMENTER,
    "Einstein": Role.NAYSAYER,
}

NONE_BEFORE = "2026-11-17T23:59:59Z"
NONE_AT = "2026-11-18T00:00:00Z"
OPERATOR_BEFORE = "2026-12-07T23:59:59Z"
OPERATOR_AT = "2026-12-08T00:00:00Z"
OPERATOR_BODY = "work\nOPERATOR-TASK: restart the host\nTIER-C-CHECK: none\nNEXT: operator"
LATE = "2026-12-13T15:42:40Z"


def _msg(body: str, *, ts: str = LATE, msg_id: str = "msg-9", **extra: Any) -> dict[str, Any]:
    return {"msg_id": msg_id, "content": body, "timestamp": ts, **extra}


def _thread(
    *messages: dict[str, Any], project: str = PROJECT, status: str = "active"
) -> dict[str, Any]:
    return {
        "thread": {"project": project, "thread_id": THREAD, "status": status},
        "messages": list(messages),
    }


class _Mcp:
    def __init__(self, answer: Any = None, *, error: Exception | None = None) -> None:
        self.answer = answer
        self.error = error
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, arguments))
        if self.error is not None:
            raise self.error
        return self.answer


def _judge(mcp: _Mcp, persona: str = "Heisenberg", roster: Mapping[str, Role] = ROSTER) -> Any:
    return asyncio.run(
        te.judge(mcp, project=PROJECT, thread_id=THREAD, persona=persona, roster=roster)
    )


# --- the helper ------------------------------------------------------------------------------


def test_helper_cutoff_boundary() -> None:
    """``posted_at`` reaches the resolver: both retirement cutoffs flip exactly at the instant."""
    before = resolve_head_handoff(_msg("x\nNEXT: none", ts=NONE_BEFORE), ROSTER)
    at = resolve_head_handoff(_msg("x\nNEXT: none", ts=NONE_AT), ROSTER)
    assert before.kind is HandoffKind.NONE and before.malformed is None
    assert at.kind is HandoffKind.ABSENT
    assert at.malformed is MalformedHandoff.LEGACY_NONE_AFTER_CUTOFF

    op_before = resolve_head_handoff(_msg(OPERATOR_BODY, ts=OPERATOR_BEFORE), ROSTER)
    op_at = resolve_head_handoff(_msg(OPERATOR_BODY, ts=OPERATOR_AT), ROSTER)
    assert op_before.kind is HandoffKind.HUMAN and op_before.malformed is None
    assert op_at.kind is HandoffKind.ABSENT
    assert op_at.malformed is MalformedHandoff.OPERATOR_RETIRED


def test_helper_field_wins_over_body() -> None:
    """``next_participant`` reaches the resolver, with the conductor's reconciliation."""
    only_field = _msg("no control line", next_participant="Heisenberg")
    got = resolve_head_handoff(only_field, ROSTER)
    assert got.kind is HandoffKind.ROLE and got.identity == "Heisenberg"
    disagree = _msg("x\nNEXT: Bohr", next_participant="Heisenberg")
    assert resolve_head_handoff(disagree, ROSTER).kind is HandoffKind.HUMAN


@pytest.mark.parametrize(
    "msg",
    [
        _msg("x\nNEXT: Heisenberg"),
        _msg("x\nNEXT: none", ts=NONE_BEFORE),
        _msg("x\nNEXT: none", ts=NONE_AT),
        _msg(OPERATOR_BODY, ts=OPERATOR_AT),
        _msg("x\nBLOCKED-ON: pr o/r#1\nNEXT: Bohr"),
        _msg("x\nNEXT: Bohr", next_participant="Heisenberg"),
        {"msg_id": "msg-1", "content": "x\nNEXT: none"},  # no timestamp: after the cutoff
    ],
)
def test_helper_equals_the_conductors_former_call(msg: dict[str, Any]) -> None:
    """The extracted helper answers what ``core.py`` computed inline before the extraction."""
    field = msg.get("next_participant")
    from spirrow_mindwire.conductor.handoff import posted_at_of

    inline = resolve_handoff(
        str(msg.get("content", "")),
        ROSTER,
        next_participant=field if isinstance(field, str) and field.strip() else None,
        posted_at=posted_at_of(msg),
    )
    assert resolve_head_handoff(msg, ROSTER) == inline


# --- the judgement ---------------------------------------------------------------------------


def test_own_role_is_eligible() -> None:
    got = _judge(_Mcp(_thread(_msg("x\nNEXT: Heisenberg", msg_id="msg-7"))))
    assert (got.eligible, got.reason, got.last_msg_id) == (True, "handoff:role", "msg-7")


def test_other_role_is_not_eligible() -> None:
    got = _judge(_Mcp(_thread(_msg("x\nNEXT: Bohr"))))
    assert (got.eligible, got.reason) == (False, "handoff:role:other")


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        ("x\nNEXT: human", "handoff:human"),
        ("x\nNEXT: pr-review o/r#3", "handoff:pr_review"),
        ("x\nBLOCKED-ON: pr o/r#1\nNEXT: Einstein", "handoff:none"),
        ("x\nBLOCKED-ON: pr o/r#1\nNEXT: Heisenberg", "handoff:absent:blocked_on_bad_wake"),
        ("x\nSTOP: done", "handoff:none"),
        ("x\nNEXT: Nobody", "handoff:absent"),
        ("no control line at all", "handoff:absent"),
    ],
)
def test_non_role_heads_are_not_eligible(body: str, reason: str) -> None:
    got = _judge(_Mcp(_thread(_msg(body))))
    assert (got.eligible, got.reason) == (False, reason)


def test_blocked_on_naming_the_persona_is_still_a_wait() -> None:
    """A wait addressed to the wake recipient is not that recipient's turn yet."""
    got = _judge(_Mcp(_thread(_msg("x\nBLOCKED-ON: pr o/r#1\nNEXT: Bohr"))), persona="Bohr")
    assert (got.eligible, got.reason) == (False, "handoff:none")


def test_field_decides_like_the_conductor() -> None:
    eligible = _judge(_Mcp(_thread(_msg("no control line", next_participant="Heisenberg"))))
    assert eligible.eligible is True
    diverged = _judge(_Mcp(_thread(_msg("x\nNEXT: Heisenberg", next_participant="Bohr"))))
    assert (diverged.eligible, diverged.reason) == (False, "handoff:human")


def test_none_cutoff_shows_in_reason() -> None:
    before = _judge(_Mcp(_thread(_msg("x\nNEXT: none", ts=NONE_BEFORE))))
    at = _judge(_Mcp(_thread(_msg("x\nNEXT: none", ts=NONE_AT))))
    assert before.reason == "handoff:none"
    assert at.reason == "handoff:absent:legacy_none_after_cutoff"
    assert before.eligible is at.eligible is False


def test_operator_cutoff_shows_in_reason() -> None:
    before = _judge(_Mcp(_thread(_msg(OPERATOR_BODY, ts=OPERATOR_BEFORE))))
    at = _judge(_Mcp(_thread(_msg(OPERATOR_BODY, ts=OPERATOR_AT))))
    assert before.reason == "handoff:human"
    assert at.reason == "handoff:absent:operator_retired"
    assert before.eligible is at.eligible is False


def test_missing_thread_is_not_eligible() -> None:
    err = MagickitMcpError("no such thread", error_type=te.NOT_FOUND_ERROR_TYPE)
    got = _judge(_Mcp(error=err))
    assert (got.eligible, got.reason, got.last_msg_id) == (False, "thread_not_found", None)


def test_other_project_is_not_eligible() -> None:
    got = _judge(_Mcp(_thread(_msg("x\nNEXT: Heisenberg"), project="spirrow-magickit")))
    assert (got.eligible, got.reason) == (False, "thread_other_project")


@pytest.mark.parametrize("status", ["resolved", "superseded"])
def test_closed_thread_is_not_eligible(status: str) -> None:
    got = _judge(_Mcp(_thread(_msg("x\nNEXT: Heisenberg"), status=status)))
    assert (got.eligible, got.reason) == (False, "thread_closed")


def test_empty_thread_is_not_eligible() -> None:
    got = _judge(_Mcp(_thread()))
    assert (got.eligible, got.reason) == (False, "thread_empty")


def test_persona_guard_unknown_name() -> None:
    """A name the roster does not hold: refused before any read."""
    mcp = _Mcp(_thread(_msg("x\nNEXT: Feynman")))
    got = _judge(mcp, persona="Feynman")
    assert (got.eligible, got.reason) == (False, "not_a_loop_persona")
    assert mcp.calls == []


def test_persona_guard_non_canonical_spelling() -> None:
    mcp = _Mcp(_thread(_msg("x\nNEXT: Heisenberg")))
    got = _judge(mcp, persona="heisenberg")
    assert (got.eligible, got.reason) == (False, "not_a_loop_persona")
    assert mcp.calls == []


def test_persona_guard_roster_identity_outside_loop_roles() -> None:
    """In the roster, addressed by the head, but not a loop role: still refused, before reading.

    The same roster resolves the head to ``ROLE`` for that identity, so only the guard stops it.
    """
    roster = cast("dict[str, Role]", {**ROSTER, "Fermi": "product_owner"})
    head = _msg("x\nNEXT: Fermi")
    resolved = resolve_head_handoff(head, roster)
    assert resolved.kind is HandoffKind.ROLE and resolved.identity == "Fermi"
    mcp = _Mcp(_thread(head))
    got = _judge(mcp, persona="Fermi", roster=roster)
    assert (got.eligible, got.reason) == (False, "not_a_loop_persona")
    assert mcp.calls == []


def test_read_is_the_one_readonly_call() -> None:
    mcp = _Mcp(_thread(_msg("x\nNEXT: Heisenberg")))
    _judge(mcp)
    assert mcp.calls == [
        ("chatroom_get_thread", {"project": PROJECT, "thread_id": THREAD, "mode": "full"})
    ]
    assert frozenset({"chatroom_get_thread"}) == te.READ_TOOLS


# --- the CLI boundary ------------------------------------------------------------------------


def _args(persona: str = "Heisenberg") -> argparse.Namespace:
    return cli._build_parser().parse_args(
        ["turn-eligible", "--project", PROJECT, "--thread", THREAD, "--persona", persona]
    )


@pytest.fixture(autouse=True)
def _roster_config(monkeypatch: pytest.MonkeyPatch) -> None:
    from spirrow_mindwire import config

    settings = SimpleNamespace(conductor=SimpleNamespace(roster=ROSTER))
    monkeypatch.setattr(config, "load_settings", lambda path=None: settings)


@pytest.mark.parametrize(
    ("body", "persona", "eligible"),
    [("x\nNEXT: Heisenberg", "Heisenberg", True), ("x\nNEXT: Bohr", "Heisenberg", False)],
)
def test_cli_exits_zero_for_both_booleans(
    body: str, persona: str, eligible: bool, capsys: pytest.CaptureFixture[str]
) -> None:
    code = te.run(_args(persona), mcp=_Mcp(_thread(_msg(body, msg_id="msg-3"))))
    out = json.loads(capsys.readouterr().out)
    assert code == 0
    assert out["eligible"] is eligible
    assert set(out) == {"eligible", "reason", "last_msg_id"}
    assert out["last_msg_id"] == "msg-3"


def test_cli_missing_thread_exits_zero_ineligible(capsys: pytest.CaptureFixture[str]) -> None:
    err = MagickitMcpError("gone", error_type=te.NOT_FOUND_ERROR_TYPE)
    assert te.run(_args(), mcp=_Mcp(error=err)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out == {"eligible": False, "reason": "thread_not_found", "last_msg_id": None}


@pytest.mark.parametrize(
    "mcp",
    [
        _Mcp(error=MagickitMcpError("transport down")),
        _Mcp(error=MagickitMcpError("refused", error_type="ChatroomPermissionError")),
        _Mcp({"unexpected": True}),
        _Mcp("not a dict"),
    ],
)
def test_cli_failed_read_exits_one_without_verdict(
    mcp: _Mcp, capsys: pytest.CaptureFixture[str]
) -> None:
    assert te.run(_args(), mcp=mcp) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("turn-eligible: cannot judge:")


def _answer(thread_id: Any = THREAD, **overrides: Any) -> dict[str, Any]:
    answer = _thread(_msg("x\nNEXT: Heisenberg"))
    if thread_id is None:
        del answer["thread"]["thread_id"]
    else:
        answer["thread"]["thread_id"] = thread_id
    answer.update(overrides)
    return answer


@pytest.mark.parametrize("thread_id", ["T-other", None, ""])
def test_answer_for_another_thread_is_a_failed_read(
    thread_id: Any, capsys: pytest.CaptureFixture[str]
) -> None:
    """An eligible head on T-b never authorises a request for T-a (PR #728 gate obj 3)."""
    assert te.run(_args(), mcp=_Mcp(_answer(thread_id))) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("turn-eligible: cannot judge:")


_ELIGIBLE = _msg("x\nNEXT: Heisenberg", msg_id="msg-1")


@pytest.mark.parametrize(
    "answer",
    [
        {"thread": {"project": PROJECT, "thread_id": THREAD, "status": "active"}},
        _answer(messages=None),
        _answer(messages={"0": _ELIGIBLE}),
        _answer(messages=[_ELIGIBLE, None]),
        _answer(messages=[_ELIGIBLE, "msg-2"]),
        _answer(messages=[_ELIGIBLE, {"content": "x\nNEXT: Bohr"}]),
        _answer(messages=[_ELIGIBLE, {"msg_id": 2, "content": "x"}]),
    ],
)
def test_malformed_messages_are_a_failed_read(
    answer: dict[str, Any], capsys: pytest.CaptureFixture[str]
) -> None:
    """A malformed collection or head is exit 1 -- never ``thread_empty``, never an older head."""
    assert te.run(_args(), mcp=_Mcp(answer)) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert captured.err.startswith("turn-eligible: cannot judge:")


def test_cli_subcommand_is_registered() -> None:
    args = _args()
    assert (args.command, args.project, args.thread, args.persona) == (
        "turn-eligible",
        PROJECT,
        THREAD,
        "Heisenberg",
    )
