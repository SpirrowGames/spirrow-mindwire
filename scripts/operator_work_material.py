"""The decision-material fields of an ``operator_work_to_human`` stop (PR-3, D-6).

Spec: T-discretion-precedents-inject-into-role-turns, Bohr msg-11551 D-6 / msg-11555 Obj-2-2 /
msg-11771 (magickit A-6), Einstein go msg-11983. The sweep wrapper's ``Push-OperatorWorkMaterial``
calls this only while ``MINDWIRE_MATERIAL_PUT_OPERATOR_WORK`` is ``on`` (off by default).

Contract:

    scripts/operator_work_material.py --project <p> --thread-id <t>

    stdout, one ASCII JSON line, exit 0:
        {"material": {"head_msg_id": "msg-9", "parked_lane": "operator_work",
                      "operator_task": "...", "precedents_state": "no_source"}}
        {"material": null, "skip": "lane=decision"}   -- the head is not an operator-work park
    exit 1, stderr names why                          -- the thread could not be read

The head is read with the composer's own tail fetch (``chatroom_get_thread``, ``mode="full"``),
uncapped, because the ``HUMAN-TASK:`` line and the markers sit at the end of the body. The mapping
is :func:`spirrow_mindwire.decision_request.operator_work.build_operator_work_material`.

**Reader of the payload.** The sweep wrapper, which forwards it to magickit's decision-material
PUT (read there by Takahito). Nothing here posts to a chatroom thread, so no chatroom fallback
surface is involved. A failure is fail-open on the wrapper side: no PUT, one log line, and the
notification goes out as before.
"""

from __future__ import annotations

import argparse
import json
import sys

from spirrow_mindwire.decision_request.cli import (
    DEFAULT_TAIL_FETCHER,
    TailFetcher,
    _run_tail_fetch,
)
from spirrow_mindwire.decision_request.operator_work import build_operator_work_material

#: No cap on the head body: the fetch returns the raw head separately anyway, and the tail body
#: itself is not used here.
_BODY_CAP = 1_000_000


def main(argv: list[str] | None = None, fetcher: TailFetcher | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--project", required=True)
    parser.add_argument("--thread-id", required=True)
    args = parser.parse_args(argv)

    try:
        tail, _total, _chars, _truncated, head_body_raw = _run_tail_fetch(
            fetcher if fetcher is not None else DEFAULT_TAIL_FETCHER,
            args.project,
            args.thread_id,
            1,
            _BODY_CAP,
        )
    except Exception as exc:
        print(
            f"operator_work_material: thread unreadable: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return 1
    if not tail:
        out: dict[str, object] = {"material": None, "skip": "no_head"}
    else:
        head_body = head_body_raw if head_body_raw is not None else tail[-1].body
        out = build_operator_work_material(tail[-1].msg_id, head_body)
    # ASCII-only stdout (D-33): the task text can be Japanese, and the wrapper reads the stream as
    # UTF-8 whatever the console code page is.
    print(json.dumps(out, ensure_ascii=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
