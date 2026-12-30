"""T-tierc-declaration-structured-field PR-A: the ``tier_c`` field, built from the body.

Acceptance cases are numbered after Bohr's §E (msg-12094, amended through msg-12102).
"""

from __future__ import annotations

import copy
import json
import random
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor import control_block as tcf
from spirrow_mindwire.conductor.control_block import (
    AbsentReason,
    FieldState,
    LineClass,
    TierCInclusionViolation,
    check_inclusion,
    control_block,
    field_state,
    observe,
    parse_tier_c,
    validate_tier_c_field,
)
from spirrow_mindwire.conductor.handoff import declares_tier_c
from spirrow_mindwire.magickit.client import MagickitMcpError
from spirrow_mindwire.magickit.gateway import (
    DISPOSITION_UNAVAILABLE_ERROR,
    DISPOSITION_VALUE_ERRORS,
    MagickitChatroomGateway,
)
from spirrow_mindwire.value_objects import Role, ThreadRef

_LS = chr(0x2028)  # LINE SEPARATOR, a splitlines() boundary
_TR = ThreadRef(project_id="spirrow-mindwire", thread_id="T-x", chatroom_uri="mc://t")
_FIXTURE = Path(__file__).parent / "data" / "tier_c_field_schema_cases.json"


def _security_body(basis: str = "SECURITY-BASIS: widen egress allow-list to all hosts") -> str:
    return (
        "Reasoning here.\n\n"
        f"{basis}\n"
        "ASK: may the allow-list be widened?\n"
        "TIER-C: security\n"
        "NEXT: human\n"
    )


# ---- §E-7: control-block extraction -------------------------------------------------------- #


def test_control_block_is_the_keyword_run_above_next() -> None:
    body = "prose\nTIER-C: cost\n\nASK: x?\nTIER-C: cost\nNEXT: human\n"
    block = control_block(body)
    assert block is not None
    assert [line for _, line in block.lines] == ["ASK: x?", "TIER-C: cost"]


def test_non_keyword_line_ends_the_block() -> None:
    body = "TIER-C: cost\nsome prose\nTIER-C-CHECK: none\nNEXT: Bohr\n"
    block = control_block(body)
    assert block is not None
    assert [line for _, line in block.lines] == ["TIER-C-CHECK: none"]


@pytest.mark.parametrize("sep", [_LS, "\r", "\r\n"])
def test_splitlines_boundaries(sep: str) -> None:
    body = f"prose{sep}ASK: decide?{sep}TIER-C: cost\nNEXT: human\n"
    parsed = parse_tier_c(body)
    assert parsed.field is not None
    assert parsed.field["labels"] == ["cost"]
    assert parsed.field["ask"] == "decide?"


def test_a2_adjacent_example_is_taken_in_by_position() -> None:
    """msg-12094 Obj-1-9: an unfenced example whose last line is a keyword line directly above the
    real NEXT is extracted. It closes (fail-closed), which is the documented limit."""
    body = "Example of a reply:\nTIER-C: irreversible\nNEXT: Bohr\n"
    parsed = parse_tier_c(body)
    assert parsed.field is not None and parsed.field["labels"] == ["irreversible"]
    assert declares_tier_c(body)


def test_stop_done_terminal_anchors_the_block() -> None:
    """msg-12092 §1: the final control line may be ``STOP: done`` (no ``NEXT:``)."""
    parsed = parse_tier_c("finished\nTIER-C-CHECK: none\nSTOP: done\n<!-- source: x -->\n")
    assert parsed.field == {"v": 1, "labels": [], "ask": None, "security_basis": None}


def test_blocked_on_line_stays_inside_the_block() -> None:
    body = "waiting\nTIER-C: cost\nBLOCKED-ON: pr o/r#1\nNEXT: Bohr\n"
    parsed = parse_tier_c(body)
    assert parsed.field is not None and parsed.field["labels"] == ["cost"]


def test_no_block_means_no_field() -> None:
    assert parse_tier_c("just prose\nNEXT: Bohr\n") == tcf.TierCParse()
    assert parse_tier_c("no next line at all") == tcf.TierCParse()


def test_checked_none() -> None:
    parsed = parse_tier_c("done\nTIER-C-CHECK: none\nNEXT: Heisenberg\n")
    assert parsed.field == {"v": 1, "labels": [], "ask": None, "security_basis": None}


def test_check_none_beside_a_label_is_declared() -> None:
    """msg-12094 §B: ``TIER-C:`` and ``TIER-C-CHECK: none`` together are the declared state."""
    parsed = parse_tier_c("x\nTIER-C-CHECK: none\nTIER-C: cost\nNEXT: human\n")
    assert parsed.field == {"v": 1, "labels": ["cost"], "ask": None, "security_basis": None}


@pytest.mark.parametrize(
    "body",
    [
        "x\nTIER-C-CHECK: maybe\nTIER-C: cost\nNEXT: human\n",
        "x\nTIER-C: cost\nTIER-C-CHECK: maybe\nNEXT: human\n",
        "x\nTIER-C-CHECK: maybe\nNEXT: Bohr\n",
    ],
)
def test_invalid_check_value_skips_the_block_whole(body: str) -> None:
    """PR #729 gate round 1 obj 2: an invalid check value is never dropped beside a label."""
    assert parse_tier_c(body) == tcf.TierCParse(skip_reason="tier_c_check_value")


def test_security_field_shape() -> None:
    parsed = parse_tier_c(_security_body())
    assert parsed.field == {
        "v": 1,
        "labels": ["security"],
        "ask": "may the allow-list be widened?",
        "security_basis": {"mode": "widen", "text": "egress allow-list to all hosts"},
    }


def test_labels_are_normalised_like_tier_c_label() -> None:
    body = "TIER-C: OTHER:  Novel Thing\nTIER-C: Unsure:Goal?\nNEXT: human\n"
    parsed = parse_tier_c(body)
    assert parsed.field is not None
    assert parsed.field["labels"] == ["other:Novel Thing", "unsure:goal?"]


# ---- §E-10: inclusion property -------------------------------------------------------------- #

_FRAGMENTS = [
    "TIER-C: security",
    "tier-c:COST",
    "  TIER-C:  irreversible  ",
    "TIER-C: other: novel",
    "TIER-C: unsure:goal?",
    "TIER-C: nonsense",
    "TIER-C:",
    "> TIER-C: goal",
    "```",
    "~~~",
    "TIER-C-CHECK: none",
    "TIER-C-CHECK: maybe",
    "ASK: what?",
    "SECURITY-BASIS: exposure src/x.py:3",
    "SECURITY-BASIS: tighten deny",
    "HUMAN-TASK: click it",
    "",
    "prose",
    "NEXT: human",
    "NEXT: Bohr",
]
_SEPS = ["\n", "\r", "\r\n", _LS, "\x0b"]


def test_inclusion_property() -> None:
    """§E-10: whenever the field has labels, the whole-body G1 scan declares (and finds each)."""
    rng = random.Random(12_094)
    for _ in range(4000):
        parts = [rng.choice(_FRAGMENTS) for _ in range(rng.randint(0, 9))]
        body = "".join(p + rng.choice(_SEPS) for p in parts) + rng.choice(["NEXT: human", ""])
        parsed = parse_tier_c(body)
        if parsed.field is not None and parsed.field["labels"]:
            assert declares_tier_c(body), body
            check_inclusion(body, parsed.field)
        if parsed.field is not None:
            assert validate_tier_c_field(parsed.field) is None


# ---- §E-14a: the shared schema fixture -------------------------------------------------------- #


def _expand(value: Any, max_chars: int) -> Any:
    if isinstance(value, dict):
        if set(value) == {"$fill"}:
            spec = value["$fill"]
            total = max_chars + spec["length_delta"]
            return spec["prefix"] + spec["char"] * (total - len(spec["prefix"]))
        return {k: _expand(v, max_chars) for k, v in value.items()}
    if isinstance(value, list):
        return [_expand(v, max_chars) for v in value]
    return value


def _fixture_cases() -> list[dict[str, Any]]:
    doc = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    assert doc["max_chars"] == tcf.FIELD_TEXT_MAX_CHARS
    return [{**c, "value": _expand(c["value"], doc["max_chars"])} for c in doc["cases"]]


@pytest.mark.parametrize("case", _fixture_cases(), ids=lambda c: c["name"])
def test_shared_schema_fixture(case: dict[str, Any]) -> None:
    assert (validate_tier_c_field(case["value"]) is None) is case["valid"]


def test_fixture_covers_limit_boundaries() -> None:
    names = {c["name"] for c in _fixture_cases()}
    assert {"label_at_limit", "label_over_limit", "ask_at_limit", "ask_over_limit"} <= names


# ---- read side ----------------------------------------------------------------------------- #


def test_field_state() -> None:
    assert field_state(None) is FieldState.ABSENT
    assert field_state({"v": 1, "labels": [], "ask": None, "security_basis": None}) is (
        FieldState.CHECKED_NONE
    )
    assert field_state({"v": 1, "labels": ["cost"], "ask": None, "security_basis": None}) is (
        FieldState.DECLARED
    )
    # §E-2: broken shape, unknown v, labels=[] with an ask — never silently "none".
    for bad in (
        {"v": 2, "labels": [], "ask": None, "security_basis": None},
        {"v": 1, "labels": [], "ask": "x", "security_basis": None},
        "garbage",
    ):
        assert field_state(bad) is FieldState.UNREADABLE


# ---- gateway --------------------------------------------------------------------------------- #


class _Caller:
    def __init__(self, result: Any = None, error: Exception | None = None) -> None:
        self.result = result if result is not None else {"msg": {"msg_id": "msg-1"}}
        self.error = error
        self.calls: list[dict[str, Any]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        assert name == "chatroom_post_message"
        self.calls.append(copy.deepcopy(arguments))  # a snapshot, not a shared reference
        if self.error is not None:
            raise self.error
        return self.result


def _records(path: Path) -> list[dict[str, Any]]:
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def _post(gw: MagickitChatroomGateway, body: str) -> str:
    return await gw.post_reply(
        _TR, author="Bohr", body=body, reply_to_msg_id=None, idempotency_key="k"
    )


@pytest.mark.anyio
async def test_flag_off_sends_no_field_and_records_flag_off(tmp_path: Path) -> None:
    """§E-12: one call, no ``tier_c``, body unchanged; record keyed by the returned msg_id."""
    log = tmp_path / "send.jsonl"
    caller = _Caller()
    gw = MagickitChatroomGateway(caller, tier_c_send_log=log)
    body = _security_body()
    assert await _post(gw, body) == "msg-1"
    assert len(caller.calls) == 1
    assert "tier_c" not in caller.calls[0]
    assert caller.calls[0]["content"] == body
    assert [(r["msg_id"], r["verdict"]) for r in _records(log)] == [("msg-1", "flag_off")]


@pytest.mark.anyio
async def test_flag_on_sends_field(tmp_path: Path) -> None:
    log = tmp_path / "send.jsonl"
    caller = _Caller()
    gw = MagickitChatroomGateway(caller, send_tier_c=True, tier_c_send_log=log)
    await _post(gw, _security_body())
    assert caller.calls[0]["tier_c"]["labels"] == ["security"]
    rec = _records(log)
    assert [(r["verdict"], r["labels"]) for r in rec] == [("sent", ["security"])]
    assert "ask" not in rec[0] and "allow-list" not in json.dumps(rec)


@pytest.mark.anyio
async def test_no_control_block_writes_no_record(tmp_path: Path) -> None:
    log = tmp_path / "send.jsonl"
    caller = _Caller()
    gw = MagickitChatroomGateway(caller, send_tier_c=True, tier_c_send_log=log)
    await _post(gw, "prose\nNEXT: Bohr\n")
    assert "tier_c" not in caller.calls[0]
    assert _records(log) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    "error",
    [
        MagickitMcpError("refused", error_type="TierCInvalidError"),
        MagickitMcpError("transport lost"),
    ],
)
async def test_refusal_or_unknown_result_is_one_call_no_retry(
    tmp_path: Path, error: MagickitMcpError
) -> None:
    """§E-13: a refusal or an unknown outcome after sending is a post failure — no second call
    without the field, and no send record (there is no msg_id)."""
    log = tmp_path / "send.jsonl"
    caller = _Caller(error=error)
    gw = MagickitChatroomGateway(caller, send_tier_c=True, tier_c_send_log=log)
    with pytest.raises(MagickitMcpError):
        await _post(gw, _security_body())
    assert len(caller.calls) == 1
    assert "tier_c" in caller.calls[0]
    assert _records(log) == []


@pytest.mark.anyio
@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (_security_body("SECURITY-BASIS: tighten a deny"), "security_basis_grammar"),
        (_security_body("SECURITY-BASIS: widen"), "security_basis_grammar"),
        # A2 type, not to the grammar: an adjacent example line the field cannot represent.
        ("Example:\nTIER-C: budget\nTIER-C: cost\nNEXT: human\n", "tier_c_line_grammar"),
        # An invalid check value beside a label (PR #729 gate round 1 obj 2).
        ("x\nTIER-C-CHECK: maybe\nTIER-C: cost\nNEXT: human\n", "tier_c_check_value"),
    ],
)
async def test_unrepresentable_block_is_skipped_once(
    tmp_path: Path, body: str, reason: str
) -> None:
    """§E-14b: one call, no ``tier_c``, body as written, G1 still closes, and the record for the
    returned msg_id is ``field_skipped:<reason>``."""
    log = tmp_path / "send.jsonl"
    caller = _Caller()
    gw = MagickitChatroomGateway(caller, send_tier_c=True, tier_c_send_log=log)
    await _post(gw, body)
    assert len(caller.calls) == 1
    assert "tier_c" not in caller.calls[0]
    assert caller.calls[0]["content"] == body
    assert declares_tier_c(body)
    assert [r["verdict"] for r in _records(log)] == [f"field_skipped:{reason}"]


@pytest.mark.anyio
async def test_skipped_post_with_lost_response_leaves_no_record(tmp_path: Path) -> None:
    """§E-14b, last clause: no response, no record — the post is ``unattributed`` (§E-15)."""
    log = tmp_path / "send.jsonl"
    caller = _Caller(error=MagickitMcpError("timeout"))
    gw = MagickitChatroomGateway(caller, send_tier_c=True, tier_c_send_log=log)
    with pytest.raises(MagickitMcpError):
        await _post(gw, _security_body("SECURITY-BASIS: widen"))
    assert _records(log) == []


@pytest.mark.anyio
async def test_a2_example_to_the_grammar_is_sent(tmp_path: Path) -> None:
    """§E-14c."""
    caller = _Caller()
    gw = MagickitChatroomGateway(caller, send_tier_c=True, tier_c_send_log=tmp_path / "s.jsonl")
    await _post(gw, "Example of a reply:\nTIER-C: irreversible\nNEXT: Bohr\n")
    assert caller.calls[0]["tier_c"]["labels"] == ["irreversible"]


# ---- gateway with a roster: disposition and tier_c together (PR #729 gate round 1 obj 3) ----- #

_ROSTER = {"Bohr": Role.PROPOSER, "Heisenberg": Role.IMPLEMENTER, "Einstein": Role.NAYSAYER}
_BLOCKED = "x\n\nTIER-C-CHECK: none\nBLOCKED-ON: thread T-1\nNEXT: Einstein\n"


class _DispositionCaller(_Caller):
    """Refuses the first call with ``error_type`` when it carries a disposition."""

    def __init__(self, error_type: str) -> None:
        super().__init__()
        self.error_type = error_type

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append(copy.deepcopy(arguments))  # a snapshot, not a shared reference
        if len(self.calls) == 1 and "disposition" in arguments:
            raise MagickitMcpError("refused", error_type=self.error_type)
        return {"msg": {"msg_id": f"msg-{len(self.calls)}"}}


@pytest.mark.anyio
async def test_roster_combined_success_sends_both_and_records_once(tmp_path: Path) -> None:
    log = tmp_path / "send.jsonl"
    caller = _Caller()
    gw = MagickitChatroomGateway(caller, roster=_ROSTER, send_tier_c=True, tier_c_send_log=log)
    assert await _post(gw, _BLOCKED) == "msg-1"
    (call,) = caller.calls
    assert call["disposition"] is not None
    assert call["tier_c"] == {"v": 1, "labels": [], "ask": None, "security_basis": None}
    assert [(r["msg_id"], r["verdict"]) for r in _records(log)] == [("msg-1", "sent")]


@pytest.mark.anyio
@pytest.mark.parametrize("error_type", [DISPOSITION_UNAVAILABLE_ERROR, *DISPOSITION_VALUE_ERRORS])
async def test_roster_disposition_fallback_keeps_tier_c(tmp_path: Path, error_type: str) -> None:
    """The disposition-only re-post keeps ``tier_c`` and writes one record, for its msg_id."""
    log = tmp_path / "send.jsonl"
    caller = _DispositionCaller(error_type)
    gw = MagickitChatroomGateway(caller, roster=_ROSTER, send_tier_c=True, tier_c_send_log=log)
    assert await _post(gw, _BLOCKED) == "msg-2"
    first, second = caller.calls
    assert "disposition" in first and "disposition" not in second
    assert (
        first["tier_c"]
        == second["tier_c"]
        == {
            "v": 1,
            "labels": [],
            "ask": None,
            "security_basis": None,
        }
    )
    assert second["content"] == _BLOCKED
    assert [(r["msg_id"], r["verdict"]) for r in _records(log)] == [("msg-2", "sent")]


@pytest.mark.anyio
async def test_roster_tier_c_refusal_is_not_retried(tmp_path: Path) -> None:
    """A Tier-C refusal on the combined request propagates: one call, no record."""
    log = tmp_path / "send.jsonl"
    caller = _DispositionCaller("TierCInvalidError")
    gw = MagickitChatroomGateway(caller, roster=_ROSTER, send_tier_c=True, tier_c_send_log=log)
    with pytest.raises(MagickitMcpError):
        await _post(gw, _BLOCKED)
    assert len(caller.calls) == 1
    assert "tier_c" in caller.calls[0] and "disposition" in caller.calls[0]
    assert _records(log) == []


@pytest.mark.anyio
async def test_inclusion_violation_posts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """§E-16: a parser that names a label the body does not declare stops the post."""
    from spirrow_mindwire.magickit import gateway as gw_mod

    bogus = tcf.TierCParse(field={"v": 1, "labels": ["cost"], "ask": None, "security_basis": None})
    monkeypatch.setattr(gw_mod, "parse_tier_c", lambda body: bogus)
    caller = _Caller()
    gw = MagickitChatroomGateway(caller, send_tier_c=True, tier_c_send_log=tmp_path / "s.jsonl")
    with pytest.raises(TierCInclusionViolation):
        await _post(gw, "no declaration\nNEXT: Bohr\n")
    assert caller.calls == []


def test_inclusion_violation_survives_python_O() -> None:  # noqa: N802 - names the flag
    """§E-16 under ``python -O``: the check is an ``if``, not an ``assert``."""
    code = (
        "from spirrow_mindwire.conductor.control_block import check_inclusion, "
        "TierCInclusionViolation\n"
        "try:\n"
        "    check_inclusion('prose\\nNEXT: Bohr', {'labels': ['cost']})\n"
        "except TierCInclusionViolation:\n"
        "    raise SystemExit(7)\n"
        "raise SystemExit(0)\n"
    )
    proc = subprocess.run([sys.executable, "-O", "-c", code], check=False)
    assert proc.returncode == 7


# ---- §E-15 / §D: observation ----------------------------------------------------------------- #

_DECL = "prose\nTIER-C: cost\nNEXT: human\n"
_COST = {"v": 1, "labels": ["cost"], "ask": None, "security_basis": None}


@pytest.mark.parametrize(
    ("verdict", "reason"),
    [
        ("flag_off", AbsentReason.FLAG_OFF),
        ("field_skipped:security_basis_grammar", AbsentReason.FIELD_SKIPPED),
        ("sent", AbsentReason.SENT_LOST),
        (None, AbsentReason.UNATTRIBUTED),
    ],
)
def test_field_absent_reasons(verdict: str | None, reason: AbsentReason) -> None:
    obs = observe(_DECL, None, verdict)
    assert [(o.cls, o.absent_reason) for o in obs.lines] == [(LineClass.FIELD_ABSENT, reason)]
    assert ("sent_lost" in obs.errors) is (reason is AbsentReason.SENT_LOST)


def test_same_body_twice_is_told_apart_by_msg_id() -> None:
    """§E-15: same thread/author/body, first flag_off, second sent and lost in storage."""
    records = {"msg-1": "flag_off", "msg-2": "sent"}
    first = observe(_DECL, None, records.get("msg-1"))
    second = observe(_DECL, None, records.get("msg-2"))
    assert first.lines[0].absent_reason is AbsentReason.FLAG_OFF
    assert second.lines[0].absent_reason is AbsentReason.SENT_LOST


def test_lost_response_and_direct_post_are_unattributed() -> None:
    """§E-15: no record for the msg_id — never sent_lost, never counted as expected."""
    obs = observe(_DECL, None, None)
    assert obs.lines[0].absent_reason is AbsentReason.UNATTRIBUTED
    assert obs.errors == ()


def test_line_classes() -> None:
    body = (
        "TIER-C: security\n"  # outside the block
        "TIER-C: nonsense\n"  # unparseable
        "prose\n"
        "TIER-C: cost\n"  # in block, in field
        "TIER-C: goal\n"  # in block, not in field
        "NEXT: human\n"
    )
    stored = {"v": 1, "labels": ["cost"], "ask": None, "security_basis": None}
    obs = observe(body, stored, "sent")
    assert [o.cls for o in obs.lines] == [
        LineClass.OUTSIDE_BLOCK,
        LineClass.UNPARSEABLE,
        LineClass.IN_FIELD,
        LineClass.LABEL_MISMATCH,
    ]


def test_lost_checked_none_field_is_sent_lost() -> None:
    """PR #729 gate round 1 obj 1: a sent checked-none field has no ``TIER-C:`` line, and its
    loss is still an error."""
    obs = observe("TIER-C-CHECK: none\nNEXT: Bohr\n", None, "sent")
    assert obs.lines == ()
    assert obs.errors == ("sent_lost",)


def test_lost_multi_label_field_is_one_error() -> None:
    obs = observe("x\nTIER-C: cost\nTIER-C: security\nNEXT: human\n", None, "sent")
    assert [o.absent_reason for o in obs.lines] == [AbsentReason.SENT_LOST] * 2
    assert obs.errors == ("sent_lost",)


def test_field_only_is_an_error() -> None:
    obs = observe("prose\nTIER-C-CHECK: none\nNEXT: Bohr\n", _COST, "sent")
    assert obs.field_only == ("cost",)
    assert "field_only" in obs.errors


def test_ask_and_basis_match_without_copying_text() -> None:
    body = _security_body()
    stored = parse_tier_c(body).field
    obs = observe(body, stored, "sent")
    assert obs.ask_match is True and obs.security_basis_match is True
    assert "allow-list" not in repr(obs)
    tampered = {**(stored or {}), "ask": "something else"}
    assert observe(body, tampered, "sent").ask_match is False
