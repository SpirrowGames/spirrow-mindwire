"""``find_triaged_relay``: the one "triaged" definition R6 and the resume share.

T-advisory-approve-relay-not-resumable PR-2 item 1 (Bohr msg-15132 / msg-15283; Einstein's go
msg-15133, confirmed on the post after msg-15379). The relay heading and the nomination's
``NEXT: pr-review <ref>`` must both name the target PR on its full ``owner/repo#number``.
"""

from __future__ import annotations

import json
from typing import Any

from spirrow_mindwire.conductor.gate_records import (
    ADVISORY_SELF_TRIAGE_INSTRUCTION,
    RELAY_AUTHOR,
    render_advisory_promoted_marker,
    render_relay_heading,
    render_verdict_base_marker,
)
from spirrow_mindwire.conductor.gate_resume import find_triaged_relay
from spirrow_mindwire.github.client import ReviewEvent
from spirrow_mindwire.naysayer.principles import objection_classes

_HEAD = "abd34c2f370ae968181f7bca4059efd9c5d00ec3"
_PR_A = "acme/widgets#7"
_PR_B = "acme/widgets#8"
_SENTINEL = "<!-- mindwire:objections v1 -->"
_ADVISORY = json.dumps(
    [
        {
            "class": next(n for n, e in objection_classes().items() if not e.blocks),
            "where": "src/y.py:7",
            "evidence": "reads oddly",
        }
    ]
)


def _relay(pr: str, *, implementer: str = "Heisenberg", base: str = "develop") -> str:
    return (
        f"{render_relay_heading(pr, _HEAD)}\n\n"
        f"VERDICT: APPROVE (ci=success)\n\n"
        f"{render_verdict_base_marker(base)}\n\n"
        f"critique\n\n{_SENTINEL}\n{_ADVISORY}\n\nVERDICT: APPROVE\n\n"
        f"<!-- mindwire:verdict head_sha={_HEAD} event={ReviewEvent.APPROVE.value} -->\n\n"
        f"{ADVISORY_SELF_TRIAGE_INSTRUCTION}\nNEXT: {implementer}"
    )


def _msg(n: int, author: str, content: str) -> dict[str, Any]:
    return {"msg_id": f"msg-{n}", "author": author, "content": content}


def _nomination(n: int, pr: str, author: str = "Heisenberg") -> dict[str, Any]:
    return _msg(n, author, f"DECIDED: advisory 1 — not worth it\n\nNEXT: pr-review {pr}")


def _find(
    messages: list[dict[str, Any]],
    pr: str,
    *,
    base: str | None = "develop",
    implementer: str | None = "Heisenberg",
) -> dict[str, Any] | None:
    return find_triaged_relay(
        messages,
        pr_ref=pr,
        head=_HEAD,
        base=base,
        nomination=messages[-1],
        implementer=implementer,
    )


def test_the_triaged_relay_is_found() -> None:
    relay = _msg(2, RELAY_AUTHOR, _relay(_PR_A))
    messages = [_msg(1, "Heisenberg", f"NEXT: pr-review {_PR_A}"), relay, _nomination(3, _PR_A)]
    assert _find(messages, _PR_A) is relay
    assert _find(messages, _PR_A, base=None) is relay


def test_a_triage_of_another_pr_on_the_same_head_is_not_found() -> None:
    """PRs A and B share head and base; only A was triaged. B is neither promoted nor resumed."""
    a_relay = _msg(2, RELAY_AUTHOR, _relay(_PR_A))
    # The nomination names B, while the only triage relay in the history names A.
    assert _find([a_relay, _nomination(3, _PR_B)], _PR_B) is None
    # A's own nomination does not find A's relay for B either.
    assert _find([a_relay, _nomination(3, _PR_A)], _PR_B) is None


def test_the_nomination_must_name_the_target_pr() -> None:
    messages = [_msg(2, RELAY_AUTHOR, _relay(_PR_A)), _nomination(3, _PR_B)]
    assert _find(messages, _PR_A) is None
    messages = [_msg(2, RELAY_AUTHOR, _relay(_PR_A)), _msg(3, "Heisenberg", "NEXT: Bohr")]
    assert _find(messages, _PR_A) is None


def test_the_nominator_must_be_the_named_implementer() -> None:
    relay = _msg(2, RELAY_AUTHOR, _relay(_PR_A))
    assert _find([relay, _nomination(3, _PR_A, author="Bohr")], _PR_A) is None
    assert _find([relay, _nomination(3, _PR_A)], _PR_A, implementer=None) is None
    other = _msg(2, RELAY_AUTHOR, _relay(_PR_A, implementer="Bohr"))
    assert _find([other, _nomination(3, _PR_A)], _PR_A) is None


def test_a_relay_after_the_nomination_or_on_another_base_is_not_found() -> None:
    nomination = _nomination(1, _PR_A)
    relay = _msg(2, RELAY_AUTHOR, _relay(_PR_A))
    assert (
        find_triaged_relay(
            [nomination, relay],
            pr_ref=_PR_A,
            head=_HEAD,
            base="develop",
            nomination=nomination,
            implementer="Heisenberg",
        )
        is None
    )
    on_main = _msg(2, RELAY_AUTHOR, _relay(_PR_A, base="main"))
    assert _find([on_main, _nomination(3, _PR_A)], _PR_A) is None


def test_a_head_already_promoted_is_not_found_again() -> None:
    relay = _msg(2, RELAY_AUTHOR, _relay(_PR_A))
    note = _msg(3, RELAY_AUTHOR, render_advisory_promoted_marker(head=_HEAD, route="merge"))
    assert _find([relay, note, _nomination(4, _PR_A)], _PR_A) is None
