"""T48 A2a: route and text of the run-end held-claim notice (pure)."""

from __future__ import annotations

import pytest

from spirrow_mindwire.conductor.handoff import parse_next_token
from spirrow_mindwire.conductor.held_claim_notice import (
    NoticeRoute,
    held_claims_log_line,
    render_held_claims_notice,
    run_end_route,
)
from spirrow_mindwire.identity.claim_gate import NoticeKind

_PR = "本文\n\nNEXT: pr-review SpirrowGames/spirrow-mindwire#1"


@pytest.mark.parametrize(
    ("post", "latest", "expected"),
    [
        ("本文\n\nNEXT: Bohr", True, NoticeRoute.POST),
        (_PR, True, NoticeRoute.POST),
        # A control post (a guard relay) was written after the role post: keep it newest.
        ("本文\n\nNEXT: Bohr", False, NoticeRoute.LOG),
        # No role post in this run: never fall back to an earlier run's handoff.
        (None, True, NoticeRoute.LOG),
        ("ASK: x\nTIER-C: goal\nNEXT: human", True, NoticeRoute.LOG),
        ("HUMAN-TASK: x\nTIER-C-CHECK: none\nNEXT: human", True, NoticeRoute.LOG),
        ("BLOCKED-ON: thread T-x\nNEXT: Bohr", True, NoticeRoute.LOG),
        ("本文\n\nSTOP: done", True, NoticeRoute.LOG),
        ("本文\n\nNEXT: human", True, NoticeRoute.LOG),
        ("本文だけ", True, NoticeRoute.LOG),
    ],
)
def test_run_end_route(post: str | None, latest: bool, expected: NoticeRoute) -> None:
    assert run_end_route(last_role_post=post, role_post_is_latest=latest) is expected


@pytest.mark.parametrize(
    "protected",
    ["ASK: x", "TIER-C: goal", "HUMAN-TASK: x", "BLOCKED-ON: thread T-x", "STOP: done"],
)
def test_each_protected_prefix_overrides_participant_handoff(protected: str) -> None:
    # Each prefix alone, next to an otherwise POST-eligible handoff, must force LOG.
    post = f"本文\n\n{protected}\nNEXT: Bohr"
    assert run_end_route(last_role_post="本文\n\nNEXT: Bohr", role_post_is_latest=True) is (
        NoticeRoute.POST
    )
    assert run_end_route(last_role_post=post, role_post_is_latest=True) is NoticeRoute.LOG


def test_notice_lists_every_claim_with_its_guidance() -> None:
    kinds = [
        NoticeKind.NOT_STARTED,
        NoticeKind.EXIT_CONFIRMED,
        NoticeKind.EXIT_UNCONFIRMED,
        NoticeKind.EXIT_UNCONFIRMED,
    ]
    body = render_held_claims_notice(kinds, last_role_post="NEXT: Bohr")
    assert "identity claim を 4 件取り" in body
    items = [line for line in body.splitlines() if line.startswith("- ")]
    assert items == [
        "- 未起動: この claim の下では何も起動していない",
        "- 終了確認済み: adapter が終了を確認した",
        "- 終了未確認: 実行全体が止まったことを確かめるまで解放しない",
        "- 終了未確認: 実行全体が止まったことを確かめるまで解放しない",
    ]


def test_quoted_handoff_matches_parse_next_token_on_multiple_next_lines() -> None:
    # The quoted line and the routing token must come from the same NEXT: occurrence.
    post = "本文\n\nNEXT: Einstein\n\n追記\n\nNEXT: Bohr"
    body = render_held_claims_notice([NoticeKind.NOT_STARTED], last_role_post=post)
    assert parse_next_token(post) == "Bohr"
    assert "`NEXT: Bohr`" in body
    assert "`NEXT: Einstein`" not in body


@pytest.mark.parametrize("post", ["本文\n\nNEXT: Bohr", _PR])
def test_notice_ends_on_human_task_and_quotes_handoff_inline(post: str) -> None:
    body = render_held_claims_notice(
        [NoticeKind.NOT_STARTED, NoticeKind.EXIT_CONFIRMED, NoticeKind.EXIT_UNCONFIRMED],
        last_role_post=post,
    )
    lines = body.splitlines()
    assert lines[-3].startswith("HUMAN-TASK: ")
    assert lines[-2:] == ["TIER-C-CHECK: none", "NEXT: human"]
    assert parse_next_token(body) == "human"
    original = post.splitlines()[-1]
    # The original control line appears only inside a sentence, never at a line start, so the
    # notice adds no second pr-review / participant handoff.
    assert f"`{original}`" in body
    assert not any(line.startswith(original) for line in lines)
    assert sum(line.startswith("NEXT:") for line in lines) == 1


def test_notice_and_log_carry_no_ids() -> None:
    kinds = [NoticeKind.EXIT_UNCONFIRMED, NoticeKind.EXIT_UNCONFIRMED]
    body = render_held_claims_notice(kinds, last_role_post="NEXT: Bohr")
    log = held_claims_log_line(kinds)
    for text in (body, log):
        assert "request_id" not in text
        assert "claim_id" not in text
    assert log == "identity_claim.held_at_run_end not_started=0 exit_confirmed=0 exit_unconfirmed=2"
