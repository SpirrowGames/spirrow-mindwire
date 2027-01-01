"""JSON codec for the :class:`ChatroomEvent` a remote turn runs (ADR-2026-10-09-23 unit 4c-3d-1).

Design: Bohr msg-15829 revision 8 D-b (go Einstein, the message after it). The Conductor sends
``payload.event`` = :func:`encode_event` of the event the local dispatch would have delivered; the
executor rebuilds it with :func:`decode_event` and hands it to the unchanged implementer adapter,
so a remote turn's prompt is built by the same ``_build_prompt`` as a local one. Not wired yet:
nothing sends or reads ``payload.event`` in 4c-3d-1.

Pure: no I/O, no logging. :func:`decode_event` raises :class:`EventCodecError` for anything it
cannot rebuild exactly (fail closed), never returns a partly-filled event.

- Every :class:`ChatroomEvent` field is encoded, and a field added later without a codec entry
  fails the suite (``tests/test_executor_event_codec.py::test_codec_covers_every_event_field``).
- ``decode_event(encode_event(e)) == e`` and the prompt is byte-identical
  (``tests/test_executor_event_codec.py::test_round_trip_keeps_event_and_prompt``).
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
from typing import Any

from ..value_objects import (
    ChatroomEvent,
    EventType,
    NewMessagePayload,
    ThreadContext,
    ThreadContextMessage,
    ThreadRef,
)

CODEC_VERSION = 1

# The optional string fields of ChatroomEvent, encoded as-is (``None`` stays ``None``).
_OPT_STR_FIELDS: tuple[str, ...] = (
    "retry_notice",
    "review_round_notice",
    "conditional_proceed_notice",
    "roster_notice",
    "references_notice",
    "precedents_notice",
    "precedents_marker",
    "git_branch",
    "resume_notice",
    "clone_retreat_notice",
)
# Every ChatroomEvent field this codec carries; the coverage test compares it with the dataclass.
ENCODED_FIELDS: frozenset[str] = frozenset(
    {
        "event_id",
        "event_type",
        "thread_ref",
        "occurred_at",
        "payload",
        "thread_context",
        "review_round",
        "thread_tags",
        *_OPT_STR_FIELDS,
    }
)


class EventCodecError(ValueError):
    """An encoded event that cannot be rebuilt exactly."""


def _msg(m: ThreadContextMessage) -> dict[str, Any]:
    return {"msg_id": m.msg_id, "author": m.author, "body": m.body}


def encode_event(event: ChatroomEvent) -> dict[str, Any]:
    """``event`` as a JSON-safe mapping (``v`` = :data:`CODEC_VERSION`)."""
    ctx = event.thread_context
    out: dict[str, Any] = {
        "v": CODEC_VERSION,
        "event_id": event.event_id,
        "event_type": event.event_type.value,
        "thread_ref": {
            "project_id": event.thread_ref.project_id,
            "thread_id": event.thread_ref.thread_id,
            "chatroom_uri": event.thread_ref.chatroom_uri,
        },
        "occurred_at": event.occurred_at.isoformat(),
        "payload": {
            "msg_id": event.payload.msg_id,
            "author": event.payload.author,
            "body": event.payload.body,
            "parent_msg_id": event.payload.parent_msg_id,
        },
        "thread_context": (
            None
            if ctx is None
            else {
                "opener": None if ctx.opener is None else _msg(ctx.opener),
                "recent": [_msg(m) for m in ctx.recent],
                "omitted_count": ctx.omitted_count,
                "total_count": ctx.total_count,
            }
        ),
        "review_round": event.review_round,
        "thread_tags": None if event.thread_tags is None else list(event.thread_tags),
    }
    for name in _OPT_STR_FIELDS:
        out[name] = getattr(event, name)
    return out


def _obj(src: Any, what: str) -> Mapping[str, Any]:
    if not isinstance(src, Mapping):
        raise EventCodecError(f"{what} is not an object")
    return src


def _str(src: Mapping[str, Any], key: str) -> str:
    value = src.get(key)
    if not isinstance(value, str):
        raise EventCodecError(f"{key} is not a string")
    return value


def _opt_str(src: Mapping[str, Any], key: str) -> str | None:
    value = src.get(key)
    if value is not None and not isinstance(value, str):
        raise EventCodecError(f"{key} is not a string or null")
    return value


def _int(src: Mapping[str, Any], key: str) -> int:
    value = src.get(key)
    if not isinstance(value, int) or isinstance(value, bool):
        raise EventCodecError(f"{key} is not an integer")
    return value


def _ctx_msg(src: Any) -> ThreadContextMessage:
    m = _obj(src, "thread context message")
    return ThreadContextMessage(
        msg_id=_str(m, "msg_id"), author=_str(m, "author"), body=_str(m, "body")
    )


def decode_event(data: Any) -> ChatroomEvent:
    """The :class:`ChatroomEvent` :func:`encode_event` produced; :class:`EventCodecError` for
    an unknown version, a missing or mistyped field, or an unknown key."""
    d = _obj(data, "event")
    if d.get("v") != CODEC_VERSION:
        raise EventCodecError("unknown event codec version")
    unknown = set(d) - ENCODED_FIELDS - {"v"}
    if unknown:
        raise EventCodecError(f"unknown event fields: {sorted(unknown)}")
    try:
        event_type = EventType(_str(d, "event_type"))
    except ValueError:
        raise EventCodecError("unknown event_type") from None
    ref = _obj(d.get("thread_ref"), "thread_ref")
    try:
        occurred_at = datetime.fromisoformat(_str(d, "occurred_at"))
    except ValueError:
        raise EventCodecError("occurred_at is not an ISO timestamp") from None
    p = _obj(d.get("payload"), "payload")
    raw_ctx = d.get("thread_context")
    ctx: ThreadContext | None = None
    if raw_ctx is not None:
        c = _obj(raw_ctx, "thread_context")
        recent = c.get("recent")
        if not isinstance(recent, list):
            raise EventCodecError("thread_context.recent is not a list")
        opener = c.get("opener")
        ctx = ThreadContext(
            opener=None if opener is None else _ctx_msg(opener),
            recent=tuple(_ctx_msg(m) for m in recent),
            omitted_count=_int(c, "omitted_count"),
            total_count=_int(c, "total_count"),
        )
    review_round = d.get("review_round")
    if review_round is not None:
        review_round = _int(d, "review_round")
    tags = d.get("thread_tags")
    thread_tags: tuple[str, ...] | None = None
    if tags is not None:
        if not isinstance(tags, list) or not all(isinstance(t, str) for t in tags):
            raise EventCodecError("thread_tags is not a list of strings")
        thread_tags = tuple(tags)
    opt = {name: _opt_str(d, name) for name in _OPT_STR_FIELDS}
    return ChatroomEvent(
        event_id=_str(d, "event_id"),
        event_type=event_type,
        thread_ref=ThreadRef(
            project_id=_str(ref, "project_id"),
            thread_id=_str(ref, "thread_id"),
            chatroom_uri=_str(ref, "chatroom_uri"),
        ),
        occurred_at=occurred_at,
        payload=NewMessagePayload(
            msg_id=_str(p, "msg_id"),
            author=_str(p, "author"),
            body=_str(p, "body"),
            parent_msg_id=_opt_str(p, "parent_msg_id"),
        ),
        thread_context=ctx,
        review_round=review_round,
        thread_tags=thread_tags,
        **opt,
    )
