"""MagickitChatroomGateway — concrete ChatroomGateway (ADR-06 §3.3, T12).

Implements :class:`spirrow_mindwire.dispatcher.gateway.ChatroomGateway` by
posting dispatcher-completed replies through the magickit
``chatroom_post_message`` MCP tool. Dispatcher-internal (not a Port, §3.3);
the transport is an injected :class:`~spirrow_mindwire.magickit.client.McpToolCaller`.

Two integration-semantics choices flagged for ADR-verify:

1. **msg_type** — a role's chatroom reply needs a `chatroom_post_message`
   ``msg_type`` (propose/question/answer/decide/report/handoff/ack). The
   ReplyDraft does not carry one, so the gateway uses a configurable default
   (``reply_msg_type``, default ``"report"``).
2. **idempotency_key (I5)** — magickit ``chatroom_post_message`` exposes no
   idempotency parameter, so the dispatcher-computed key cannot be passed to
   the ChatRoom. The key is **accepted for contract compatibility but
   currently unused** (there is no magickit field to carry it). ChatRoom-side
   dedup stays Phase 2 (the original ADR-06 I5 note: "ChatRoom 側 dedup
   サポートが未実装なら Phase 2 対応") and is wired in when magickit adds an
   idempotency field.

``disposition`` (T-next-line-carries-who-not-why Slice 3, Bohr msg-5175 §3 /
msg-5179 §3): when the reply ends in ``NEXT: none`` with a valid ``STOP:`` line
directly above it, the parsed disposition is sent with the post
(:func:`~spirrow_mindwire.conductor.disposition.body_disposition`). An ``ABSENT``
or ``MALFORMED`` line sends nothing, and magickit records the post exactly as
before. A disposition magickit refuses never blocks the post: it is re-sent without the
field (see :data:`DISPOSITION_VALUE_ERRORS`). The wake is resolved on the
conductor roster, so the gateway needs one; a gateway built without a roster
(the watcher loop) never sends a disposition.

``tier_c`` (T-tierc-declaration-structured-field PR-A, Bohr msg-12094 §C as amended through
msg-12102): the gateway builds the structured Tier-C field from the body's control block
(:func:`~spirrow_mindwire.conductor.control_block.parse_tier_c`) and sends it only when
``send_tier_c`` is on (default off; turned on once Magickit accepts the field). It never re-posts
without the field: a refusal of ``tier_c`` propagates as a post failure (msg-12094 Obj-1-6). A block
the field cannot represent is skipped before the one and only call (msg-12096 Obj-2-3). After a
successful response it appends one send record keyed by the returned ``msg_id`` (msg-12100) to
``tier_c_send_log`` — the §D observation's only join key; no record is written without a
``msg_id``. Pinned by
``tests/test_control_block.py::test_refusal_or_unknown_result_is_one_call_no_retry`` (one call,
no retry, no record), ``::test_unrepresentable_block_is_skipped_once`` and
``::test_flag_off_sends_no_field_and_records_flag_off``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from ..conductor.control_block import (
    VERDICT_FIELD_SKIPPED_PREFIX,
    VERDICT_FLAG_OFF,
    VERDICT_SENT,
    check_inclusion,
    parse_tier_c,
)
from ..conductor.disposition import body_disposition
from ..filesystem.file_lock import APPEND_LOCK_WAIT_S, held_lock
from ..value_objects import Role, ThreadRef
from .client import MagickitMcpError, McpToolCaller

logger = logging.getLogger(__name__)

#: magickit #98's refusal when the identity registry could not answer the disposition checks. The
#: one disposition refusal that is not about the value.
DISPOSITION_UNAVAILABLE_ERROR = "DispositionValidationUnavailableError"

#: magickit #98's refusals of the disposition VALUE. The value comes from the agent's own ``STOP:``
#: line, not from configuration, so a refusal here is the agent's mistake, and it is the same
#: mistake every time the same context is replayed. Propagating it would drop the whole post,
#: leave the head where it was, and relaunch the agent into the same mistake on every tick: a
#: permanent stall (PR #455 naysayer, REQUEST_CHANGES). So the post is re-sent WITHOUT the field
#: and the refusal is logged at ERROR. The thread moves, magickit records a null disposition (no
#: false claim is stored), and the malformed line stays in the body for the digest to see.
DISPOSITION_VALUE_ERRORS = frozenset(
    {
        "DispositionInvalidError",
        "DispositionHumanNotAllowedError",
        "DispositionWakeUnknownError",
    }
)


def _extract_msg_id(result: Any) -> str:
    msg = result.get("msg") if isinstance(result, dict) else None
    msg_id = msg.get("msg_id") if isinstance(msg, dict) else None
    if isinstance(msg_id, str):
        return msg_id
    raise MagickitMcpError(f"chatroom_post_message returned no msg_id: {result!r}")


class MagickitChatroomGateway:
    """Posts replies to the magickit chatroom via ``chatroom_post_message``.

    Conforms to :class:`~spirrow_mindwire.dispatcher.gateway.ChatroomGateway`.
    """

    def __init__(
        self,
        mcp: McpToolCaller,
        *,
        reply_msg_type: str = "report",
        roster: Mapping[str, Role] | None = None,
        send_tier_c: bool = False,
        tier_c_send_log: Path | None = None,
    ) -> None:
        self._mcp = mcp
        self._reply_msg_type = reply_msg_type
        self._roster = roster
        self._send_tier_c = send_tier_c
        self._tier_c_send_log = tier_c_send_log

    def _tier_c_plan(self, body: str) -> tuple[dict[str, Any] | None, str | None]:
        """``(field to send, send-record verdict)``. ``(None, None)``: nothing to say or record.

        The inclusion check runs whatever the flag, so a parser regression is loud before it is
        ever switched on (msg-12098 Obj-3-5): :class:`TierCInclusionViolation` propagates and
        nothing is posted.
        """
        parsed = parse_tier_c(body)
        if parsed.field is not None:
            check_inclusion(body, parsed.field)
        if parsed.field is None and parsed.skip_reason is None:
            return None, None
        if not self._send_tier_c:
            return None, VERDICT_FLAG_OFF
        if parsed.skip_reason is not None:
            return None, VERDICT_FIELD_SKIPPED_PREFIX + parsed.skip_reason
        return parsed.field, VERDICT_SENT

    def _record_tier_c_send(
        self,
        thread_ref: ThreadRef,
        msg_id: str,
        verdict: str | None,
        tier_c: Mapping[str, Any] | None,
    ) -> None:
        """Append the msg_id-keyed send record (msg-12100). Labels only, never ask/basis text."""
        if verdict is None:
            return
        labels = list(tier_c["labels"]) if tier_c is not None else []
        logger.info(
            "tier_c send: thread=%s msg_id=%s verdict=%s labels=%s",
            thread_ref.thread_id,
            msg_id,
            verdict,
            labels,
        )
        if self._tier_c_send_log is None:
            return
        row = {
            "ts": datetime.now(UTC).isoformat(),
            "project": thread_ref.project_id,
            "thread_id": thread_ref.thread_id,
            "msg_id": msg_id,
            "verdict": verdict,
            "labels": labels,
        }
        try:
            self._tier_c_send_log.parent.mkdir(parents=True, exist_ok=True)
            with (
                held_lock(self._tier_c_send_log, APPEND_LOCK_WAIT_S),
                self._tier_c_send_log.open("a", encoding="utf-8") as fh,
            ):
                fh.write(json.dumps(row, ensure_ascii=False) + "\n")
        except OSError:
            # The post already landed; a lost record only makes this msg_id ``unattributed``.
            logger.exception("tier_c send record not written: msg_id=%s", msg_id)

    async def post_reply(
        self,
        thread_ref: ThreadRef,
        *,
        author: str,
        body: str,
        reply_to_msg_id: str | None,
        idempotency_key: str,
        role: Role | None = None,
    ) -> str:
        # idempotency_key is computed by the dispatcher (I5) but magickit
        # chatroom_post_message has no idempotency field, so it is accepted for
        # contract compatibility but currently unused → ChatRoom-side dedup is
        # Phase 2 (original ADR-06 I5 note).
        _ = idempotency_key
        arguments: dict[str, Any] = {
            "project": thread_ref.project_id,
            "thread_id": thread_ref.thread_id,
            "msg_type": self._reply_msg_type,
            "author": author,  # I3 v2.2 (ADR-06 amendment): author = instance_id
            "content": body,
        }
        if reply_to_msg_id is not None:
            arguments["reply_to"] = reply_to_msg_id
        # D-1 (T-dispatched-turn-gets-one-message). Sent, never silently dropped:
        # a ``RoleNotAllowed`` from the far end is the gate WORKING (that identity
        # may not claim that role) and must propagate, not be retried without the
        # role — retrying without it is disarming the check, not recovering from it.
        #
        # One thing this cannot do from here: the chatroom drops an unverified role
        # for an author with no registered identity, posting the message anyway with
        # ``role: null``. So the value lands only for authors registered in magickit.
        # The conductor authors under the roster persona (``Einstein`` …), which is
        # registered — non-null roles from manual turns by those same names are the
        # evidence — but a harness-only author would silently record null.
        if role is not None:
            arguments["role"] = role.value
        tier_c, tier_c_verdict = self._tier_c_plan(body)
        if tier_c is not None:
            arguments["tier_c"] = tier_c
        disposition = (
            body_disposition(body, self._roster, posted_at=datetime.now(UTC))
            if self._roster is not None
            else None
        )
        if disposition is None:
            result = await self._mcp.call_tool("chatroom_post_message", arguments)
            msg_id = _extract_msg_id(result)
            self._record_tier_c_send(thread_ref, msg_id, tier_c_verdict, tier_c)
            return msg_id
        try:
            result = await self._mcp.call_tool(
                "chatroom_post_message", {**arguments, "disposition": disposition}
            )
        except MagickitMcpError as exc:
            # A refusal of the DISPOSITION is answered by posting without it. The body still
            # carries the ``STOP:`` line, which is what the park-wake tick and the digest classify
            # from (magickit msg-1015 v11 §1), so nothing is lost. Any OTHER refusal (``role``,
            # an unknown author, a resolved thread...) propagates exactly as it did before
            # Slice 3: those checks concern configuration, and retrying past them would disarm
            # them. The disposition is different: an agent wrote it (DISPOSITION_VALUE_ERRORS).
            if exc.error_type == DISPOSITION_UNAVAILABLE_ERROR:
                logger.warning(
                    "disposition not sent (identity registry unavailable): thread=%s author=%s "
                    "disposition=%s — posting without it; the STOP: line stays in the body",
                    thread_ref.thread_id,
                    author,
                    disposition,
                )
            elif exc.error_type in DISPOSITION_VALUE_ERRORS:
                logger.error(
                    "disposition refused (%s): thread=%s author=%s disposition=%s — posting "
                    "without it so the head moves; magickit records a null disposition",
                    exc.error_type,
                    thread_ref.thread_id,
                    author,
                    disposition,
                )
            else:
                raise
            result = await self._mcp.call_tool("chatroom_post_message", arguments)
        msg_id = _extract_msg_id(result)
        self._record_tier_c_send(thread_ref, msg_id, tier_c_verdict, tier_c)
        return msg_id


__all__ = ["DISPOSITION_UNAVAILABLE_ERROR", "DISPOSITION_VALUE_ERRORS", "MagickitChatroomGateway"]
