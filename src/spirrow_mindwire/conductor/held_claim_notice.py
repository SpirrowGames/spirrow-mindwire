"""Run-end notice for identity claims held in a run: where it goes and what it says (T48 A2a).

Pure functions only; the conductor wiring that calls them at run end is increment A2b.

Design: T48 msg-14601 (Bohr, rules 1-3), Einstein's go that answered it (advisories 1-2).

- :func:`run_end_route` decides POST or LOG from the run's last role post. A post is allowed only
  when that post is still the newest message of the thread and its last control line hands to a
  participant or to ``pr-review``. Everything else is LOG, so a Tier-C ask, a ``HUMAN-TASK:``, a
  ``BLOCKED-ON:`` wait, a ``STOP:`` line, a control post written after it (a guard relay), or a
  run with no role post at all is never overwritten. Pinned by
  ``tests/test_held_claim_notice.py::test_run_end_route`` and, per protected prefix next to an
  otherwise eligible handoff, by
  ``tests/test_held_claim_notice.py::test_each_protected_prefix_overrides_participant_handoff``.
- :func:`render_held_claims_notice` puts every held claim of the run in one post, quotes the
  original control line inside a sentence (never at the start of a line) and ends on
  ``HUMAN-TASK:`` / ``TIER-C-CHECK: none`` / ``NEXT: human``. Pinned by
  ``tests/test_held_claim_notice.py::test_notice_ends_on_human_task_and_quotes_handoff_inline``.
- The claim inputs of both functions are :class:`NoticeKind` values only, so no claim record and
  no ``request_id`` / ``claim_id`` of a claim reaches the notice or the log line. The notice also
  quotes the role post's last ``NEXT:`` line; text that line itself carries is not filtered.
  Pinned by ``tests/test_held_claim_notice.py::test_notice_and_log_carry_no_ids``.
- The quoted ``NEXT:`` line is the last one in the post, the same occurrence
  :func:`parse_next_token` routes on. Pinned by
  ``tests/test_held_claim_notice.py::test_quoted_handoff_matches_parse_next_token_on_multiple_next_lines``.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Literal

from ..identity.claim_gate import NoticeKind
from .handoff import HUMAN_TOKEN, parse_next_token


class NoticeRoute(StrEnum):
    """Where the run-end notice goes."""

    POST = "post"
    LOG = "log"


# A post carrying any of these is a human decision, hand work, a wait or a stop: kept as the
# newest message, so the notice goes to the log only (msg-14601 rule 2).
_KEEP_PREFIXES = ("TIER-C:", "ASK:", "HUMAN-TASK:", "BLOCKED-ON:", "STOP:")
_NEXT_LINE = re.compile(r"^NEXT:.*$", re.MULTILINE)

_KIND_TEXT = {
    NoticeKind.NOT_STARTED: "未起動: この claim の下では何も起動していない",
    NoticeKind.EXIT_CONFIRMED: "終了確認済み: adapter が終了を確認した",
    NoticeKind.EXIT_UNCONFIRMED: "終了未確認: 実行全体が止まったことを確かめるまで解放しない",
}


def _last_next_line(body: str) -> str | None:
    lines = _NEXT_LINE.findall(body)
    return lines[-1].strip() if lines else None


def run_end_route(*, last_role_post: str | None, role_post_is_latest: bool) -> NoticeRoute:
    """POST only when the run's last role post is the newest message and hands to a participant
    or ``pr-review``; LOG otherwise (msg-14601 rules 1-2; Einstein's go on it, advisory 1)."""
    if last_role_post is None or not role_post_is_latest:
        return NoticeRoute.LOG
    for line in last_role_post.splitlines():
        if line.strip().startswith(_KEEP_PREFIXES):
            return NoticeRoute.LOG
    token = parse_next_token(last_role_post)
    if token is None or token in (HUMAN_TOKEN, "none"):
        return NoticeRoute.LOG
    return NoticeRoute.POST


def render_held_claims_notice(kinds: Sequence[NoticeKind], *, last_role_post: str) -> str:
    """One post for every held claim of the run (msg-14601 rule 3). Call only on POST."""
    original = _last_next_line(last_role_post) or ""
    items = "\n".join(f"- {_KIND_TEXT[k]}" for k in kinds)
    return (
        "Conductor notice — identity claim held at run end\n\n"
        f"この run では identity claim を {len(kinds)} 件取り、run の終わりにまだ残っています。\n\n"
        f"{items}\n\n"
        f"この run の最後の handoff は `{original}` でした。"
        "claim を片付けたら、そこから再開してください。\n\n"
        "HUMAN-TASK: この run の identity claim を確かめ、解放してよいものを解放してから、"
        "上に書いた handoff からスレッドを再開する\n"
        "TIER-C-CHECK: none\n"
        f"NEXT: {HUMAN_TOKEN}"
    )


def held_claims_log_line(kinds: Sequence[NoticeKind]) -> str:
    """The one log line that stands in for the notice. Counts per kind only, no IDs."""
    counts = Counter(kinds)
    parts = " ".join(f"{k.value}={counts.get(k, 0)}" for k in NoticeKind)
    return f"identity_claim.held_at_run_end {parts}"


@dataclass(frozen=True)
class NoticePlan:
    """What the run end does with its held claims: ``route`` and the text for that route
    (the post body on POST, the log line on LOG)."""

    route: NoticeRoute
    text: str


def plan_held_claims_notice(
    *,
    held: Collection[str],
    kinds: Mapping[str, NoticeKind],
    last_role_post_id: str | None,
    last_role_post: str | None,
    latest_msg_id: str | None,
) -> NoticePlan:
    """The run-end plan for a run that holds at least one claim (T48 A2b-2a, msg-14964).

    Call it only when ``held`` is non-empty: a run with no held claim returns before this and
    reads nothing (that early return is the caller's, A2b-2b).

    ``last_role_post_id`` / ``last_role_post`` are the last post by the dispatched identity that
    this run observed after dispatch (A2b-1a). That is a post under the dispatched identity's
    ``author``, not a proof of who sent it: the identity claim gates spawning only, and
    ``author`` is written by the caller (msg-14958, msg-14959). ``latest_msg_id`` is the id of
    the newest message, read just before this call; ``None`` means it could not be read.

    - ``kinds`` whose keys are not exactly ``held`` (a classification that failed or stopped
      part-way: a missing, extra or substituted key) gives LOG with an ID-free line, never a
      post (msg-14957 advisory 2). A ``held`` that repeats a request id is treated the same
      way, so one classification is never counted twice; the conductor passes its
      ``_held_claims`` keys, which are unique.
    - Otherwise ``role_post_is_latest`` is true only when both ids are known and equal; the
      route itself is :func:`run_end_route`'s.

    Pinned by ``tests/test_held_claim_notice_plan.py``.
    """
    if len(set(held)) != len(held) or set(kinds) != set(held):
        return NoticePlan(
            NoticeRoute.LOG,
            f"identity_claim.held_at_run_end kinds_incomplete held={len(held)} kinds={len(kinds)}",
        )
    ordered = [kinds[request_id] for request_id in held]
    is_latest = last_role_post_id is not None and latest_msg_id == last_role_post_id
    route = run_end_route(last_role_post=last_role_post, role_post_is_latest=is_latest)
    if route is NoticeRoute.POST and last_role_post is not None:
        return NoticePlan(
            NoticeRoute.POST, render_held_claims_notice(ordered, last_role_post=last_role_post)
        )
    return NoticePlan(NoticeRoute.LOG, held_claims_log_line(ordered))


#: The two claim-time verdicts that get a notice (T48 A3, msg-15470 / msg-15472).
ClaimTimeVerdict = Literal["refused", "unknown"]

#: The English heading and the log event per verdict. ``unknown`` asserts no outcome: Magickit
#: may have settled the claim for us and only the answer was lost (PR #795 gate Obj-1).
_CLAIM_TIME_TITLE: dict[str, str] = {
    "refused": "identity claim refused",
    "unknown": "identity claim result unknown",
}
_CLAIM_TIME_EVENT: dict[str, str] = {
    "refused": "identity_claim.refused",
    "unknown": "identity_claim.result_unknown",
}

_CLAIM_TIME_HEAD = {
    "refused": "identity claim を取れませんでした(拒否)",
    "unknown": "identity claim の取得結果が分かりません(取得結果不明)",
}

_CLAIM_TIME_BODY = {
    "refused": (
        "claim の持ち主は Magickit ホストで `{cmd}` を実行して確かめてください。"
        "この conductor 自身が以前に出した、取得結果不明の要求が残っている可能性もあります。"
    ),
    "unknown": (
        "応答が失われたため、こちらがすでに claim を取っている可能性もあります。"
        "自動では取り直さないので、Magickit ホストで `{cmd}` を実行し、今の状態を確かめてください。"
        "なお、Magickit が claim を確定した直後に conductor が落ちた場合はこの通知も出ず、"
        "次の試みが拒否されるまで自動では見つかりません。"
    ),
}


def _one_line(value: str) -> str:
    """``value`` with every control character (line breaks included) replaced by a space, so a
    field cannot start a line of its own (no injected ``NEXT:``). Pure. Pinned by
    ``tests/test_conductor_claim_time_notice.py``
    ``::test_holder_value_with_line_break_cannot_add_a_control_line``.
    """
    return "".join(" " if _is_control(ch) else ch for ch in value)


def _is_control(ch: str) -> bool:
    code = ord(ch)
    return code < 0x20 or 0x7F <= code < 0xA0 or ch in "\u2028\u2029"


def render_claim_time_notice(
    verdict: ClaimTimeVerdict,
    *,
    project: str,
    identity: str,
    thread_id: str,
    executor: str,
    last_role_post: str,
    list_command: str,
    holder_thread_id: str | None = None,
    holder_executor: str | None = None,
    replayed: bool = False,
) -> str:
    """The claim-time notice for a ``refused`` or ``unknown`` claim answer (T48 A3).

    There is no automatic resend (msg-14204): a resend could have settled a lost answer by
    itself, and that is now left to a person running ``--list`` (msg-14205 advisory 1). A
    conductor crash right after Magickit settles the claim leaves no notice, and nothing finds it
    until the next attempt is refused (msg-14205 advisory 2; stated in the ``unknown`` text).

    The four 「取得を試みた側」 fields are the requesting side's (msg-15472 Obj-2-4). A
    ``refused`` notice also has a separate 「持ち主」 line from Magickit's ``holder.thread_id`` /
    ``holder.executor`` (T48-OPEN-1, msg-15613 §2); with no holder it says 「持ち主: 不明」, and
    names the replay as the reason only when ``replayed`` is set (Einstein msg-15612 advisory 6).
    Every field and ``list_command`` passes :func:`_one_line`, so none can start a line of its
    own. The quoted handoff ``original`` is a single ``^NEXT:.*$`` match from
    :func:`_last_next_line`, so it holds no ``\n``; ``.`` still matches ``\r`` and ``\u2028``,
    which :meth:`str.splitlines` treats as breaks, so it passes :func:`_one_line` too. Pinned by
    ``tests/test_conductor_claim_time_notice.py::test_list_command_with_line_break_cannot_add_a_control_line``
    and ``::test_holder_value_with_line_break_cannot_add_a_control_line``. No
    ``request_id`` / ``claim_id`` is a parameter, so none can reach the text. Pinned by
    ``tests/test_conductor_claim_time_notice.py::test_refused_notice_shows_holder_fields``,
    ``::test_refused_notice_without_holder_says_unknown`` and
    ``::test_holder_value_with_line_break_cannot_add_a_control_line``. Ends on the same
    control lines as the run-end notice (msg-15470 Gap 2). Pinned by
    ``tests/test_conductor_claim_time_notice.py::test_refused_notice_shows_requesting_side_and_no_ids``
    and ``::test_unknown_notice_heading_asserts_no_outcome``.
    """
    original = _one_line(_last_next_line(last_role_post) or "")
    who = (
        f"取得を試みた側: project={_one_line(project)} identity={_one_line(identity)} "
        f"thread={_one_line(thread_id)} executor={_one_line(executor)}"
    )
    holder = ""
    if verdict == "refused":
        if holder_thread_id is not None or holder_executor is not None:
            holder = (
                f"持ち主: thread={_one_line(holder_thread_id or '?')} "
                f"executor={_one_line(holder_executor or '?')}\n\n"
            )
        elif replayed:
            holder = "持ち主: 不明(再送への答えには持ち主が含まれません)\n\n"
        else:
            holder = "持ち主: 不明\n\n"
    return (
        f"Conductor notice — {_CLAIM_TIME_TITLE[verdict]}\n\n"
        f"{_CLAIM_TIME_HEAD[verdict]}。{who}\n\n"
        f"{holder}"
        f"{_CLAIM_TIME_BODY[verdict].format(cmd=_one_line(list_command))}\n\n"
        f"この run の最後の handoff は `{original}` でした。"
        "claim の状態を確かめたら、そこから再開してください。\n\n"
        "HUMAN-TASK: identity claim の状態を Magickit ホストで確かめ、"
        "上に書いた handoff からスレッドを再開する\n"
        "TIER-C-CHECK: none\n"
        f"NEXT: {HUMAN_TOKEN}"
    )


def claim_time_log_line(verdict: ClaimTimeVerdict) -> str:
    """The one log line that stands in for the claim-time notice: the verdict only, no IDs."""
    return f"{_CLAIM_TIME_EVENT[verdict]} verdict={verdict}"
