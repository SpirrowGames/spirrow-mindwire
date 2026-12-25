"""PR-5a: the stop-time observation computed from the one re-read after the stop.

Design: Bohr msg-13890 §1 (re-read after the stop), Einstein round 28 (Obj-28-1 boundary,
Obj-28-2 origin hash, Obj-28-3 response completeness vs stop boundary).
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from spirrow_mindwire.secretary_shadow.stop_ledger import (
    BOUNDARY_UNKNOWN,
    ORDER_UNVERIFIED,
    ORIGIN_CHANGED,
    STOP_READ_FAILED,
    stop_observation,
)


def _m(n: int, body: str, author: str = "Bohr", role: str = "proposer") -> dict[str, str]:
    return {"msg_id": f"msg-{n}", "content": body, "author": author, "role": role}


def _sha(body: str) -> str:
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _obs(
    msgs: list[dict[str, str]],
    *,
    origin: str | None = "msg-3",
    stop: str | None = None,
    origin_body: str | None = None,
    count: int | None = None,
    last: str | None = None,
) -> dict[str, Any]:
    return stop_observation(
        list(msgs),
        msg_count=len(msgs) if count is None else count,
        last_msg_id=(msgs[-1]["msg_id"] if msgs else None) if last is None else last,
        origin_msg_id=origin,
        origin_sha256=None if origin_body is None else _sha(origin_body),
        stop_msg_id=stop,
        read_at="2026-12-25T00:00:00Z",
    )


def test_d1_shaped_normal_case() -> None:
    msgs = [_m(1, "x"), _m(2, "y"), _m(3, "go"), _m(4, "notice", "conductor-relay", "relay")]
    obs = _obs(msgs, stop="msg-4", origin_body="go")
    assert obs["observation_missing_reason"] is None
    assert obs["inspected"]["whole_thread"] is True
    assert obs["common_exclusion_hit"] is False
    assert obs["posts_after_origin"] == [
        {"msg_id": "msg-4", "author": "conductor-relay", "role": "relay"}
    ]
    assert obs["after_stop_count"] == 0


def test_exclusion_after_stop_does_not_count() -> None:
    msgs = [_m(3, "go"), _m(4, "notice"), _m(5, "TIER-C: security\nNEXT: human")]
    obs = _obs(msgs, stop="msg-4", origin_body="go")
    assert obs["inspected"]["whole_thread"] is True
    assert obs["common_exclusion_hit"] is False
    assert obs["exclusion_hit_ids"] == []
    assert obs["after_stop_count"] == 1
    assert [p["msg_id"] for p in obs["posts_after_origin"]] == ["msg-4"]


def test_exclusion_before_stop_counts() -> None:
    msgs = [_m(2, "TIER-C: cost\nNEXT: human"), _m(3, "go"), _m(4, "SECURITY-BASIS: widen x y")]
    obs = _obs(msgs, stop="msg-4", origin_body="go")
    assert obs["common_exclusion_hit"] is True
    assert obs["exclusion_hit_ids"] == ["msg-2", "msg-4"]


def test_unsure_label_counts_and_goal_does_not() -> None:
    assert _obs([_m(3, "TIER-C: unsure:goal?")])["common_exclusion_hit"] is True
    assert _obs([_m(3, "TIER-C: goal")])["common_exclusion_hit"] is False


def test_no_stop_post_boundary_is_origin() -> None:
    msgs = [_m(3, "go"), _m(4, "TIER-C: security")]
    obs = _obs(msgs, origin_body="go")
    assert obs["common_exclusion_hit"] is False
    assert obs["posts_after_origin"] == []
    assert obs["after_stop_count"] == 1


def test_read_failed() -> None:
    row = stop_observation(
        None,
        msg_count=None,
        last_msg_id=None,
        origin_msg_id="msg-3",
        origin_sha256=None,
        stop_msg_id=None,
        read_at=None,
    )
    assert row["observation_missing_reason"] == STOP_READ_FAILED
    assert row["inspected"] is None and row["common_exclusion_hit"] is None


def test_origin_unavailable_keeps_response_completeness_apart() -> None:
    msgs = [_m(1, "x"), _m(2, "y")]
    obs = _obs(msgs, origin=None)
    assert obs["inspected"]["whole_thread"] is True
    assert obs["inspected"]["count"] == 2
    assert obs["observation_missing_reason"] == BOUNDARY_UNKNOWN
    assert obs["common_exclusion_hit"] is None


def test_incomplete_response_is_not_whole_thread() -> None:
    msgs = [_m(3, "go")]
    assert _obs(msgs, count=5)["inspected"]["whole_thread"] is False
    assert _obs(msgs, last="msg-9")["inspected"]["whole_thread"] is False


def test_missing_origin_or_stop_in_list_is_boundary_unknown() -> None:
    msgs = [_m(1, "x"), _m(2, "y")]
    assert _obs(msgs)["observation_missing_reason"] == BOUNDARY_UNKNOWN
    msgs = [_m(3, "go")]
    assert _obs(msgs, stop="msg-4")["observation_missing_reason"] == BOUNDARY_UNKNOWN


def test_origin_edited_is_origin_changed() -> None:
    obs = _obs([_m(3, "go, edited")], origin_body="go")
    assert obs["observation_missing_reason"] == ORIGIN_CHANGED
    assert obs["common_exclusion_hit"] is None


def test_unordered_list_is_order_unverified() -> None:
    obs = _obs([_m(4, "a"), _m(3, "go")])
    assert obs["observation_missing_reason"] == ORDER_UNVERIFIED
    assert (
        _obs([{"msg_id": "head", "content": "go"}], origin="head")["observation_missing_reason"]
        == ORDER_UNVERIFIED
    )


def test_no_body_fragment_in_row() -> None:
    secret = "draft-project-alpha the body text"
    msgs = [_m(3, secret), _m(4, "TIER-C: security body-two")]
    text = json.dumps(_obs(msgs, stop="msg-4", origin_body=secret))
    assert "project-alpha" not in text and "body-two" not in text
