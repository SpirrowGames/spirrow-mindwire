"""event_codec (ADR-2026-10-09-23 unit 4c-3d-1, Bohr msg-15829 revision 8 D-b)."""

from __future__ import annotations

import dataclasses
import json
from datetime import UTC, datetime
from typing import Any

import pytest

from spirrow_mindwire.adapters.implementer import _build_prompt
from spirrow_mindwire.executor_pool.event_codec import (
    _OPT_STR_FIELDS,
    ENCODED_FIELDS,
    EventCodecError,
    decode_event,
    encode_event,
)
from spirrow_mindwire.value_objects import (
    ChatroomEvent,
    EventType,
    NewMessagePayload,
    Role,
    ThreadContext,
    ThreadContextMessage,
    ThreadRef,
)


def _base(**over: Any) -> ChatroomEvent:
    kw: dict[str, Any] = {
        "event_id": "01JEVENT",
        "event_type": EventType.NEW_MESSAGE,
        "thread_ref": ThreadRef("spirrow-playproof", "T-x", "chatroom://spirrow-playproof/T-x"),
        "occurred_at": datetime(2027, 1, 1, 14, 59, 0, 123456, tzinfo=UTC),
        "payload": NewMessagePayload("msg-9", "Bohr", "do the work\nNEXT: Heisenberg", None),
    }
    kw.update(over)
    return ChatroomEvent(**kw)


_CTX = ThreadContext(
    opener=ThreadContextMessage("msg-1", "Fermi", "opener"),
    recent=(ThreadContextMessage("msg-7", "Einstein", "go"), ThreadContextMessage("m8", "B", "")),
    omitted_count=5,
    total_count=9,
)


def _variants() -> list[tuple[str, ChatroomEvent]]:
    out: list[tuple[str, ChatroomEvent]] = [("defaults", _base())]
    out.append(("parent", _base(payload=NewMessagePayload("m", "a", "b", "msg-8"))))
    out.append(("ctx", _base(thread_context=_CTX)))
    out.append(("ctx-no-opener", _base(thread_context=ThreadContext(None, (), 0, 1))))
    out.append(("round", _base(review_round=2)))
    out.append(("tags", _base(thread_tags=("n3-sensitive", "x"))))
    out.append(("tags-empty", _base(thread_tags=())))
    for name in _OPT_STR_FIELDS:
        out.append((name, _base(**{name: f"{name} text"})))
        out.append((f"{name}-empty", _base(**{name: ""})))
    everything = {name: f"{name}!" for name in _OPT_STR_FIELDS}
    out.append(
        ("all", _base(thread_context=_CTX, review_round=3, thread_tags=("t",), **everything))
    )
    return out


def test_codec_covers_every_event_field() -> None:
    assert {f.name for f in dataclasses.fields(ChatroomEvent)} == ENCODED_FIELDS


@pytest.mark.parametrize("event", [e for _, e in _variants()], ids=[n for n, _ in _variants()])
def test_round_trip_keeps_event_and_prompt(event: ChatroomEvent) -> None:
    wire = json.loads(json.dumps(encode_event(event)))  # survives the JSON trip Magickit makes
    back = decode_event(wire)
    assert back == event
    assert _build_prompt(back, Role.IMPLEMENTER) == _build_prompt(event, Role.IMPLEMENTER)


def _wire(**over: Any) -> dict[str, Any]:
    wire = encode_event(_base(thread_context=_CTX))
    wire.update(over)
    return wire


@pytest.mark.parametrize(
    "data",
    [
        None,
        [],
        _wire(v=2),
        {k: v for k, v in _wire().items() if k != "v"},
        _wire(extra="x"),
        _wire(event_type="nope"),
        _wire(event_id=None),
        _wire(occurred_at="yesterday"),
        _wire(thread_ref="T-x"),
        _wire(thread_ref={"project_id": "p", "thread_id": "t"}),
        _wire(payload={"msg_id": "m", "author": "a", "body": 1, "parent_msg_id": None}),
        _wire(payload={"msg_id": "m", "author": "a", "body": "b", "parent_msg_id": 3}),
        _wire(thread_context={"opener": None, "recent": "x", "omitted_count": 0, "total_count": 0}),
        _wire(
            thread_context={"opener": None, "recent": [], "omitted_count": True, "total_count": 0}
        ),
        _wire(thread_context={"opener": 1, "recent": [], "omitted_count": 0, "total_count": 0}),
        _wire(review_round="2"),
        _wire(thread_tags="a"),
        _wire(thread_tags=["a", 1]),
        _wire(retry_notice=5),
    ],
)
def test_undecodable_event_fails_closed(data: Any) -> None:
    with pytest.raises(EventCodecError):
        decode_event(data)
