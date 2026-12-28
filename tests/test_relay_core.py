"""Side W pure logic (thread T-role-sessions-cannot-post-to-related-threads, design v0.10)."""

from __future__ import annotations

import pytest

from spirrow_mindwire.relay.core import (
    GUARD_CONTROL_LINE,
    GUARD_LIMIT,
    GUARD_MARKER,
    KNOWN_ERROR_TEXTS,
    MAX_RELAYS_PER_TURN,
    RELAY_FAILED_TEXT,
    RelaySendGuard,
    drop_relay_messages,
    is_relay_message,
    role_error_text,
)

HEADER = "<!-- mindwire:relay v1 origin=spirrow-mindwire/T-x head=msg-12 persona=Bohr -->"


def _msg(relay_origin: object, content: str) -> dict[str, object]:
    return {"relay_origin": relay_origin, "content": content}


def test_relay_needs_origin_and_header() -> None:
    assert is_relay_message(_msg({"project": "p"}, HEADER + "\nbody"))
    assert not is_relay_message(_msg(None, HEADER + "\nbody"))
    assert not is_relay_message(_msg({"project": "p"}, "body\n" + HEADER))
    assert not is_relay_message(_msg({"project": "p"}, HEADER[:-4] + " x -->\nbody"))
    assert not is_relay_message({"relay_origin": {"p": 1}})


def test_is_relay_independent_of_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # Obj-8-2: clearing / rotating the relay principal, or a restart, does not change the verdict.
    msg = _msg({"project": "p"}, HEADER + "\nbody")
    before = is_relay_message(msg)
    for value in ("", "google:other@example.invalid"):
        monkeypatch.setenv("MINDWIRE_RELAY_PRINCIPAL", value)
        assert is_relay_message(msg) is before is True


def test_role_error_text_never_carries_server_details() -> None:
    secret_bits = ("google:relay@example.invalid", "T-target", "ya29.tok")
    for error_type in [*KNOWN_ERROR_TEXTS, "SomethingNew", None, 3]:
        text = role_error_text(error_type)
        assert not any(bit in text for bit in secret_bits)
    assert role_error_text("SomethingNew") == RELAY_FAILED_TEXT
    assert role_error_text("RelayTurnLimit") == KNOWN_ERROR_TEXTS["RelayTurnLimit"]


def test_guard_admits_at_most_three() -> None:
    guard = RelaySendGuard()
    assert MAX_RELAYS_PER_TURN == 3
    assert [guard.check("report") for _ in range(3)] == [None, None, None]
    assert guard.check("report") == GUARD_LIMIT


@pytest.mark.parametrize(
    "body", ["x\nNEXT: Bohr", "STOP: done", "  blocked-on: thread T-a", "TIER-C: security"]
)
def test_guard_refuses_control_lines_without_counting(body: str) -> None:
    guard = RelaySendGuard(limit=1)
    assert guard.check(body) == GUARD_CONTROL_LINE
    assert guard.check("plain") is None


def test_guard_refuses_marker() -> None:
    assert RelaySendGuard().check("a <!-- mindwire:relay v1 --> b") == GUARD_MARKER


def test_drop_relay_keeps_the_head_handoff() -> None:
    head = {"relay_origin": None, "content": "work\nNEXT: Einstein"}
    relay = _msg({"project": "p"}, HEADER + "\nfyi")
    lookalike = {"relay_origin": None, "content": HEADER + "\nforged"}
    assert drop_relay_messages([head, relay]) == [head]
    assert drop_relay_messages([head, relay, lookalike]) == [head, lookalike]


def test_guard_refuses_every_routing_control_keyword() -> None:
    """msg-13726 advisory 6: parity with the conductor's control vocabulary."""
    from spirrow_mindwire.conductor.control_block import CONTROL_BLOCK_KEYWORDS

    for kw in (*CONTROL_BLOCK_KEYWORDS, "NEXT", "STOP", "CONTINUE"):
        assert RelaySendGuard().check(f"report\n{kw}: x") == GUARD_CONTROL_LINE, kw
