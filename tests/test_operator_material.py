"""PR-3 of T-discretion-precedents-inject-into-role-turns: the operator-work PUT fields and the
precedents keys the composer CLI copies off the head it read.

Design: rev.1 D-3 / D-6 (Bohr msg-11551), rev.2 D-3 (msg-11553), rev.3 Obj-2-2 (msg-11555),
magickit A-6 as relayed in msg-11771, Einstein go msg-11983. The wrapper half (switch, what goes on
the wire, how a refusal is recorded) is pinned in tests/Test-DecisionComposerWiring.ps1.
"""

from __future__ import annotations

import json
from io import StringIO

import pytest

from spirrow_mindwire.decision_request import cli as cli_mod
from spirrow_mindwire.decision_request import operator_material as om
from spirrow_mindwire.decision_request.cli import TailFetcher, TailFetchResult
from spirrow_mindwire.decision_request.value_objects import ThreadTailMessage
from spirrow_mindwire.precedents import FetchState, render_precedents_marker

_SET = "a" * 64
_INJ = "b" * 64
_TASK = "staging の DB を再起動する。本番には実行しない"


def _human_task_body(task: str = _TASK, *, marker: str | None = None) -> str:
    body = f"作業をお願いします。\n\nHUMAN-TASK: {task}\nTIER-C-CHECK: none\nNEXT: human"
    if marker is not None:
        body += "\n\n" + marker
    return body


_OK_MARKER = render_precedents_marker(FetchState.OK, _SET, _INJ)
_NO_SOURCE_MARKER = render_precedents_marker(FetchState.NO_SOURCE, None, None)


# --------------------------------------------------------------------------- #
# operator_material_fields
# --------------------------------------------------------------------------- #


def test_human_task_head_gives_the_three_a6_fields() -> None:
    out = om.operator_material_fields("msg-9", _human_task_body())
    assert out == {
        "fields": {
            "head_msg_id": "msg-9",
            "parked_lane": "operator_work",
            "operator_task": _TASK,
        }
    }


def test_task_is_the_text_after_the_colon_trimmed() -> None:
    out = om.operator_material_fields("msg-9", _human_task_body("   run it   "))
    assert out["fields"]["operator_task"] == "run it"


def test_long_task_is_sent_whole() -> None:
    # A-6 refuses over 500 chars with a 400; mindwire neither cuts nor withholds it (msg-11771).
    task = "あ" * 600 + "。本番には実行しない"
    out = om.operator_material_fields("msg-9", _human_task_body(task))
    assert out["fields"]["operator_task"] == task
    assert len(out["fields"]["operator_task"]) == 610


def test_no_marker_no_precedents_keys() -> None:
    fields = om.operator_material_fields("msg-9", _human_task_body())["fields"]
    assert not any(k.startswith("precedents") for k in fields)


def test_ok_marker_copied() -> None:
    fields = om.operator_material_fields("msg-9", _human_task_body(marker=_OK_MARKER))["fields"]
    assert fields["precedents_state"] == "ok"
    assert fields["precedents_hash"] == _SET
    assert fields["precedents_injected_hash"] == _INJ


def test_non_ok_marker_carries_state_only() -> None:
    fields = om.operator_material_fields("msg-9", _human_task_body(marker=_NO_SOURCE_MARKER))[
        "fields"
    ]
    assert fields["precedents_state"] == "no_source"
    assert "precedents_hash" not in fields
    assert "precedents_injected_hash" not in fields


@pytest.mark.parametrize(
    "body",
    [
        "Tier-C です。\nASK: 決めてください\nTIER-C: cost\nNEXT: human",
        "plain handoff\nNEXT: Bohr",
        "",
    ],
)
def test_head_that_is_not_work_by_hand_is_skipped(body: str) -> None:
    out = om.operator_material_fields("msg-10", body)
    assert set(out) == {"skip"}
    assert "msg-10" in out["skip"]


def test_head_without_msg_id_is_skipped() -> None:
    assert set(om.operator_material_fields("", _human_task_body())) == {"skip"}


# --------------------------------------------------------------------------- #
# operator_material.main
# --------------------------------------------------------------------------- #


def _head_fetcher(result: tuple[str, str] | None) -> om.HeadFetcher:
    async def fetch(project: str, thread_id: str) -> tuple[str, str] | None:
        assert (project, thread_id) == ("p", "T-op")
        return result

    return fetch


def test_main_prints_fields_ascii(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(om, "DEFAULT_HEAD_FETCHER", _head_fetcher(("msg-9", _human_task_body())))
    assert om.main(["--project", "p", "--thread-id", "T-op"]) == 0
    out = capsys.readouterr().out
    assert out.isascii()
    assert json.loads(out)["fields"]["operator_task"] == _TASK


def test_main_empty_thread_is_a_skip(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(om, "DEFAULT_HEAD_FETCHER", _head_fetcher(None))
    assert om.main(["--project", "p", "--thread-id", "T-op"]) == 0
    assert json.loads(capsys.readouterr().out) == {"skip": "thread has no message"}


def test_main_unreadable_thread_exits_1(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    async def boom(project: str, thread_id: str) -> tuple[str, str] | None:
        raise RuntimeError("down")

    monkeypatch.setattr(om, "DEFAULT_HEAD_FETCHER", boom)
    assert om.main(["--project", "p", "--thread-id", "T-op"]) == 1
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "thread unreadable: RuntimeError: down" in captured.err


def test_default_head_fetcher_uses_the_pre_cap_body(monkeypatch: pytest.MonkeyPatch) -> None:
    import asyncio

    long_body = "x" * 9000 + "\n" + _human_task_body()

    async def fake_tail(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        assert count == 1
        capped = long_body[:body_cap]
        msg = ThreadTailMessage(msg_id="msg-9", author="Bohr", body=capped)
        return (msg,), 5, len(capped), capped != long_body, long_body

    monkeypatch.setattr(cli_mod, "_default_fetch_tail", fake_tail)
    assert asyncio.run(om._default_fetch_head("p", "T-op")) == ("msg-9", long_body)


# --------------------------------------------------------------------------- #
# cli.py: precedents extras of the head the composer read
# --------------------------------------------------------------------------- #


def _fetch_of(head_body: str) -> TailFetcher:
    async def fetch(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        msgs = (ThreadTailMessage(msg_id="msg-2", author="b", body=head_body[:body_cap]),)
        return msgs, 1, len(msgs[0].body), len(head_body) > body_cap, head_body

    return fetch


def _cli_extras(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    fetch: TailFetcher,
) -> dict[str, str]:
    monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", fetch)
    payload = {
        "schema_version": 1,
        "project": "p",
        "thread_id": "T-x",
        "last_msg_id": "msg-2",
        "stop_reason": "human",
        "rounds": 1,
        "thread_title": "t",
        "tail_requested": 3,
        "total_messages": 1,
        "tail": [],
    }
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(payload)))
    assert cli_mod.main(["--backend", "stub", "--tail", "3", "--body-cap", "4000"]) == 0
    extras: dict[str, str] = json.loads(capsys.readouterr().out)["extras"]
    return extras


def test_cli_precedents_extras_absent_without_marker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    extras = _cli_extras(monkeypatch, capsys, _fetch_of("question?\nNEXT: human"))
    assert not any(k.startswith("precedents") for k in extras)


def test_cli_precedents_extras_copy_an_ok_marker_past_the_cap(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # The marker sits at the end of the body, past the 4000-char cap: read from the pre-cap body.
    body = "x" * 5000 + "\nNEXT: human\n" + _OK_MARKER
    extras = _cli_extras(monkeypatch, capsys, _fetch_of(body))
    assert extras["precedents_state"] == "ok"
    assert extras["precedents_hash"] == _SET
    assert extras["precedents_injected_hash"] == _INJ


def test_cli_precedents_extras_state_only_when_not_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    extras = _cli_extras(monkeypatch, capsys, _fetch_of("q\nNEXT: human\n" + _NO_SOURCE_MARKER))
    assert extras["precedents_state"] == "no_source"
    assert "precedents_hash" not in extras


def test_cli_drops_a_composer_supplied_precedents_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    original = cli_mod._build_composer

    def build(backend: str, identity: str, **kwargs: object) -> object:
        composer = original(backend, identity, **kwargs)  # type: ignore[arg-type]
        composer.last_extras = {"precedents_hash": "pv1:" + "f" * 64}  # type: ignore[attr-defined]
        return composer

    monkeypatch.setattr(cli_mod, "_build_composer", build)
    extras = _cli_extras(monkeypatch, capsys, _fetch_of("q\nNEXT: human"))
    assert "precedents_hash" not in extras
