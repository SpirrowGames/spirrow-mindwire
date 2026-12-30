"""The decision-material PUT fields of a head that parks on work by hand (PR-3, D-6).

Thread: T-discretion-precedents-inject-into-role-turns. Design rev.1 D-6 (Bohr msg-11551), the
full-text / no-excerpt rule of rev.3 (msg-11555, Obj-2-2) and magickit's A-6 contract as relayed
in msg-11771: the field is the existing ``operator_task``, its value is the text after the colon of
the ``HUMAN-TASK:`` line with only the surrounding whitespace trimmed, one line, at most 500
characters on the receiver, which refuses a longer one with a 400 and never truncates it.

An ``operator_work_to_human`` stop has no decision, so the composer is not run (T-next-operator-
is-silent D4'). The sweep wrapper's ``Push-OperatorWorkMaterial`` calls this module instead, and
only while ``MINDWIRE_MATERIAL_PUT_OPERATOR_WORK=on``:

    uv run python -m spirrow_mindwire.decision_request.operator_material \\
        --project <p> --thread-id <t>

    stdout, one ASCII JSON line, exit 0:
        {"fields": {"head_msg_id": "msg-9", "parked_lane": "operator_work",
                    "operator_task": "...", "precedents_state": "no_source"}}
        {"skip": "<why>"}     -- the head this read is not a work-by-hand head
    exit 1, stderr names why -- the thread could not be read

Nothing here measures the task's length: it is sent as written, and a refusal is magickit's to
give and the wrapper's to record from the actual response (Einstein msg-11983).

**Reader of the payload.** The sweep wrapper, which forwards ``fields`` to magickit's decision
material (read there by Takahito on the board card). Nothing here posts to a chatroom thread, so no
chatroom fallback surface is involved.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Awaitable, Callable
from typing import Any

from spirrow_mindwire.conductor.parked_lane import ParkedLane, classify_parked
from spirrow_mindwire.precedents import marker_fields, parse_precedents_marker

#: ``(head_msg_id, head_body)`` of the thread's last message, body exactly as the chatroom returned
#: it. ``None`` when the thread has no message.
HeadFetcher = Callable[[str, str], Awaitable[tuple[str, str] | None]]


def operator_material_fields(head_msg_id: str, head_body: str) -> dict[str, Any]:
    """``{"fields": {...}}`` for a work-by-hand head, otherwise ``{"skip": <why>}``.

    The lane and the task come from :func:`classify_parked`, the same reader the board's parked
    index uses, so the card and the index cannot disagree about which head is work by hand. The
    task is passed through untouched: no cut, no excerpt
    (``tests/test_operator_material.py::test_long_task_is_sent_whole``). The precedents keys are
    the head's own marker (:func:`marker_fields`); no marker, no keys
    (``tests/test_operator_material.py::test_no_marker_no_precedents_keys``).
    """
    if not head_msg_id:
        return {"skip": "head has no msg_id"}
    parked = classify_parked(head_body)
    if parked.lane is not ParkedLane.OPERATOR_WORK:
        return {"skip": f"head {head_msg_id} is lane={parked.lane.value}, not operator_work"}
    if not parked.operator_task:
        return {"skip": f"head {head_msg_id} has no task line"}
    fields: dict[str, Any] = {
        "head_msg_id": head_msg_id,
        "parked_lane": ParkedLane.OPERATOR_WORK.value,
        "operator_task": parked.operator_task,
    }
    fields.update(marker_fields(parse_precedents_marker(head_body)))
    return {"fields": fields}


async def _default_fetch_head(project: str, thread_id: str) -> tuple[str, str] | None:
    """The thread's last message through the same tool the composer's tail fetch uses."""
    from .cli import _default_fetch_tail

    tail, _total, _chars, _truncated, head_body_raw = await _default_fetch_tail(
        project, thread_id, 1, 1 << 30
    )
    if not tail:
        return None
    return tail[-1].msg_id, head_body_raw if head_body_raw is not None else tail[-1].body


#: Swappable in tests, like :data:`.cli.DEFAULT_TAIL_FETCHER`.
DEFAULT_HEAD_FETCHER: HeadFetcher = _default_fetch_head


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="operator_material",
        description="Decision-material PUT fields of a work-by-hand head (PR-3, D-6).",
    )
    parser.add_argument("--project", required=True)
    parser.add_argument("--thread-id", required=True)
    args = parser.parse_args(argv)

    import asyncio

    fetcher = DEFAULT_HEAD_FETCHER

    async def _run() -> tuple[str, str] | None:
        return await fetcher(args.project, args.thread_id)

    try:
        head = asyncio.run(_run())
    except Exception as exc:
        print(f"operator_material: thread unreadable: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    out = {"skip": "thread has no message"} if head is None else operator_material_fields(*head)
    # ASCII-only stdout (D-33): the task is usually Japanese and the wrapper reads the stream as
    # UTF-8 whatever the console code page is.
    print(json.dumps(out, ensure_ascii=True))
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
