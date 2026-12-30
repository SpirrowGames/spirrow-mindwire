"""Turn class (``short`` / ``normal``) of a sweep LAUNCH candidate.

T-role-lane-starves-under-one-launch-per-tick, design v2 §1 (Bohr msg-12268, target and negative
set) and v3/v4 (msg-12270 / msg-12272). ``short`` is closed to one kind: a LAUNCH whose head is a
MERGE-SELF relay naming a persona. Everything else is ``normal``. The class orders the sweep's
role lane and nothing else (deploy/lib/SweepFairness.ps1, tests/Test-SweepFairness.ps1).

The positive head is built with the real :func:`render_merge_self_line`, so a change to the mark
that the reader does not follow reds this file.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.gate_records import MERGE_WAIT_LINE, render_merge_self_line
from spirrow_mindwire.conductor.head_skip import (
    Decision,
    Record,
    commit_terminal,
    operator_release,
    record_from_json,
    record_to_json,
)
from spirrow_mindwire.conductor.turn_class import (
    NORMAL,
    SHORT,
    classify_turn,
    head_is_merge_self,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_SCRIPT_PATH = _REPO_ROOT / "scripts" / "head_skip_decide.py"


def _load_cli_module() -> Any:
    spec = importlib.util.spec_from_file_location("_turn_class_cli_test_module", _SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_MODULE = _load_cli_module()
_T0 = datetime(2026, 12, 15, 0, 0, 0, tzinfo=UTC)

MERGE_SELF_HEAD = (
    "Gate APPROVE.\n\n"
    f"{render_merge_self_line('SpirrowGames/spirrow-mindwire#900', 'abc1234')}\n\n"
    "NEXT: Heisenberg"
)
PLAIN_RELAY_HEAD = "Gate APPROVE.\n\nNEXT: Heisenberg"
MERGE_WAIT_HEAD = f"Gate APPROVE.\n\n{MERGE_WAIT_LINE}\nNEXT: human"
GATE_HEAD = "Pushed.\n\nNEXT: pr-review SpirrowGames/spirrow-mindwire#900"
# The mark only counts at column zero (is_merge_self_relay): quoted or indented is not a relay.
INDENTED_MARK_HEAD = "  MERGE-SELF: pr=o/r#1 head=abc1234\n\nNEXT: Heisenberg"


# --- the pure classifier --------------------------------------------------------------------------


def test_head_is_merge_self_reads_the_real_rendered_line() -> None:
    assert head_is_merge_self(MERGE_SELF_HEAD) is True
    for body in (PLAIN_RELAY_HEAD, MERGE_WAIT_HEAD, GATE_HEAD, INDENTED_MARK_HEAD, ""):
        assert head_is_merge_self(body) is False, body


def test_head_is_merge_self_error_is_false() -> None:
    # A body that makes the reader raise (not a str) is "normal", never an exception out.
    assert head_is_merge_self(None) is False  # type: ignore[arg-type]


def test_classify_positive_merge_self_launch_naming_a_persona() -> None:
    assert classify_turn(decision=Decision.LAUNCH, token="heisenberg", merge_self=True) == SHORT


@pytest.mark.parametrize(
    ("decision", "token", "merge_self"),
    [
        (Decision.LAUNCH, "heisenberg", False),  # relay without the mark
        (Decision.LAUNCH, "pr-review", True),  # gate token
        (Decision.LAUNCH, "human", True),  # stop token
        (Decision.LAUNCH, "none", True),
        (Decision.LAUNCH, "", True),  # unresolved NEXT
        (Decision.DEFER, "heisenberg", True),  # not a launch
        (Decision.SKIP, "heisenberg", True),
    ],
)
def test_classify_negative(decision: Decision, token: str, merge_self: bool) -> None:
    assert classify_turn(decision=decision, token=token, merge_self=merge_self) == NORMAL


# --- the observation field ------------------------------------------------------------------------


def test_record_round_trip_and_old_records_read_false() -> None:
    rec = Record(last_observed_head_msg_id="msg-1", last_observed_merge_self=True)
    assert record_from_json(record_to_json(rec)) == rec
    plain = Record(last_observed_head_msg_id="msg-1")
    assert "last_observed_merge_self" not in record_to_json(plain)
    assert record_from_json({"last_observed_head_msg_id": "msg-1"}) == plain
    # Only a JSON true reads as seen.
    garbage = record_from_json({"last_observed_merge_self": "yes"})
    assert garbage is not None and garbage.last_observed_merge_self is False


def test_terminal_and_release_carry_the_observation() -> None:
    rec = Record(head_msg_id_at_launch="msg-1", last_observed_merge_self=True)
    assert commit_terminal(reason="x", head_msg_id="msg-1", record=rec).last_observed_merge_self
    assert operator_release(record=rec, journal={"request_id": "r"}).last_observed_merge_self


# --- decide: the verdict carries turn_class, also on a head-cache hit -----------------------------


class _FakeMcp:
    def __init__(self, bodies: dict[str, tuple[str, str] | None]) -> None:
        self._bodies = bodies

    async def call_tool(self, name: str, params: dict[str, object]) -> object:
        result = self._bodies.get(str(params["thread_id"]))
        if result is None:
            return {"messages": []}
        msg_id, body = result
        return {"messages": [{"msg_id": msg_id, "content": body}]}


def _decide(
    monkeypatch: pytest.MonkeyPatch,
    bodies: dict[str, tuple[str, str] | None],
    candidates: list[dict[str, Any]],
    state: dict[str, Record],
    now: datetime = _T0,
) -> tuple[dict[str, Record], dict[str, dict[str, Any]]]:
    fake = _FakeMcp(bodies)
    monkeypatch.setattr(_MODULE, "StreamableHttpChatroomMcp", lambda *_a, **_k: fake)
    new_state, verdicts = asyncio.run(
        _MODULE._decide_all(
            project="p", candidates=candidates, state=state, now=now, mode="decide", url=None
        )
    )
    return new_state, {str(v["thread_id"]): v for v in verdicts}


def test_decide_classifies_fetched_heads(monkeypatch: pytest.MonkeyPatch) -> None:
    bodies: dict[str, tuple[str, str] | None] = {
        "T-merge": ("msg-m", MERGE_SELF_HEAD),
        "T-plain": ("msg-p", PLAIN_RELAY_HEAD),
        "T-gate": ("msg-g", GATE_HEAD),
        "T-wait": ("msg-w", MERGE_WAIT_HEAD),
        "T-unread": None,
    }
    cands = [
        {"thread_id": t, "head_msg_id": (b or ("msg-u", ""))[0], "control_state": "run"}
        for t, b in bodies.items()
    ]
    _, by = _decide(monkeypatch, bodies, cands, {})
    assert by["T-merge"]["decision"] == "launch"
    assert by["T-merge"]["turn_class"] == SHORT
    assert by["T-merge"]["commit_launch_payload"]["merge_self"] is True
    assert by["T-plain"]["turn_class"] == NORMAL
    assert by["T-gate"]["turn_class"] == NORMAL
    assert by["T-wait"]["turn_class"] == NORMAL
    assert by["T-unread"]["turn_class"] == NORMAL


def test_decide_cache_hit_replays_the_class_of_the_same_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cands = [{"thread_id": "T-merge", "head_msg_id": "msg-m", "control_state": "run"}]
    state, by = _decide(monkeypatch, {"T-merge": ("msg-m", MERGE_SELF_HEAD)}, cands, {})
    assert by["T-merge"]["turn_class"] == SHORT
    assert state["T-merge"].last_observed_merge_self is True
    # Next tick, same head, inside the TTL: no fetch (the fake would fail it) and still short.
    state2, by2 = _decide(monkeypatch, {}, cands, state, now=_T0 + timedelta(minutes=5))
    assert by2["T-merge"]["head_fetched"] is False
    assert by2["T-merge"]["turn_class"] == SHORT
    # A new head (any message after the relay) is fetched again and classified on its own body.
    cands_new = [{"thread_id": "T-merge", "head_msg_id": "msg-n", "control_state": "run"}]
    _, by3 = _decide(
        monkeypatch,
        {"T-merge": ("msg-n", PLAIN_RELAY_HEAD)},
        cands_new,
        state2,
        now=_T0 + timedelta(minutes=6),
    )
    assert by3["T-merge"]["turn_class"] == NORMAL


def test_commit_launch_keeps_the_observation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cands = [{"thread_id": "T-merge", "head_msg_id": "msg-m", "control_state": "run"}]
    _, by = _decide(monkeypatch, {"T-merge": ("msg-m", MERGE_SELF_HEAD)}, cands, {})
    state_path = tmp_path / "head_skip.json"
    rec = _MODULE._apply_commit_launch(
        state_path=state_path, payload=by["T-merge"]["commit_launch_payload"], now=_T0
    )
    assert rec.last_observed_merge_self is True
    on_disk = json.loads(state_path.read_text(encoding="utf-8"))
    assert on_disk["T-merge"]["last_observed_merge_self"] is True
