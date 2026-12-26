"""D-3e one fetch per tick / A→B swap, D-3k bounce record (msg-12875, msg-12907)."""

from __future__ import annotations

from spirrow_mindwire.decider.etiquette_canonical import (
    CanonicalPerTick,
    CanonicalText,
    bounce_record,
    bounce_text,
    build_messages,
    log_fields,
)
from spirrow_mindwire.decider.etiquette_verdict import EtiquetteVerdict, check_reply

A = CanonicalText("a" * 40, "sa", "# T\n## 2. 手段の決め方\nbody-A only\n")
B = CanonicalText("b" * 40, "sb", "# T\n## 2. 手段の決め方\nbody-B only\n")
ASK = "ASK: フレーム数か実時間か、どちらで測りますか"
RAW = '{"verdict": "violates", "requirement": "2. 手段の決め方", "span": "どちらで測りますか"}'


def test_one_fetch_per_tick() -> None:
    calls: list[int] = []

    def fetch() -> CanonicalText:
        calls.append(1)
        return A

    c = CanonicalPerTick(fetch)
    assert c.get(1) is A and c.get(1) is A
    assert len(calls) == 1
    c.get(2)
    assert len(calls) == 2


def test_fetch_error_is_unavailable_for_that_tick() -> None:
    def boom() -> CanonicalText:
        raise OSError("down")

    assert CanonicalPerTick(boom).get(1) is None


def test_swap_a_to_b_in_one_process() -> None:
    current = [A]
    c = CanonicalPerTick(lambda: current[0])
    assert "body-A only" in build_messages(c.get(1) or A, ASK)[0]["content"]
    current[0] = B
    canon = c.get(2)
    assert canon is B
    msgs = build_messages(canon, ASK)
    assert "body-B only" in msgs[0]["content"] and "body-A only" not in msgs[0]["content"]
    assert msgs[1] == {"role": "user", "content": ASK}
    reply = check_reply(RAW, canonical_text=canon.text, ask=ASK)
    assert reply.verdict is EtiquetteVerdict.VIOLATES
    assert log_fields(canon)["etiquette_commit"] == B.commit
    assert f"@{'b' * 12}" in bounce_text(canon, reply) and "a" * 12 not in bounce_text(canon, reply)


def test_bounce_record_fields() -> None:
    reply = check_reply(RAW, canonical_text=A.text, ask=ASK)
    rec = bounce_record(A, reply)
    assert rec["etiquette_commit"] == A.commit
    assert rec["requirement"] == "2. 手段の決め方"
    assert rec["span"] == "どちらで測りますか"
