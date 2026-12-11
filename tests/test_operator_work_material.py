"""T-discretion-precedents-inject-into-role-turns PR-3 — the Python half of D-6 and the precedents
keys on the decision-material PUT.

Spec: Bohr msg-11551 D-6, rev.2 msg-11553 D-3, rev.3 msg-11555 Obj-2-2, msg-11771 (magickit A-6:
``operator_task`` is the text after the colon of the ``HUMAN-TASK:`` line, surrounding whitespace
trimmed, never cut), Einstein go msg-11983.

Pinned here: :func:`build_operator_work_material` (the A-6 fields, the full task, the precedents
keys only when the head has a marker, no material for a head that is not an operator-work park),
``scripts/operator_work_material.py`` (its stdout contract and its failure exit), and the
composer CLI's ``--precedents-fields`` (keys only with the flag; without it the envelope is what it
was before PR-3). The wrapper half (the switch, the PUT, the refusal log) is in
``tests/Test-DecisionComposerWiring.ps1`` ('PR-3 ...').
"""

from __future__ import annotations

import importlib.util
import json
import sys
from io import StringIO
from pathlib import Path
from types import ModuleType

import pytest
import test_decision_request as _tdr

from spirrow_mindwire.decision_request.cli import TailFetcher, TailFetchResult, main
from spirrow_mindwire.decision_request.operator_work import (
    PRECEDENTS_KEYS,
    build_operator_work_material,
    precedents_fields,
)
from spirrow_mindwire.decision_request.value_objects import ThreadTailMessage
from spirrow_mindwire.precedents import FetchState, render_precedents_marker

_SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "operator_work_material.py"

_SET = "a" * 64
_INJ = "b" * 64
_LONG_TASK = "run the migration by hand on the host; " + "x" * 600


def _load_script() -> ModuleType:
    spec = importlib.util.spec_from_file_location("_operator_work_material_test_module", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_CLI = _load_script()


def _human_task_head(task: str, marker: str | None = None) -> str:
    body = f"Body text.\n\nHUMAN-TASK: {task}\nTIER-C-CHECK: none\nNEXT: human\n"
    if marker is not None:
        body += "\n" + marker
    return body


def _ok_marker() -> str:
    return render_precedents_marker(FetchState.OK, _SET, _INJ)


def _fetch_of(head_body: str, head_id: str = "msg-9") -> TailFetcher:
    async def fetch(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        msgs = (ThreadTailMessage(msg_id=head_id, author="Einstein", body=head_body[:body_cap]),)
        return msgs, 1, len(msgs[0].body), len(head_body) > body_cap, head_body

    return fetch


# --------------------------------------------------------------------------------------------- #
# precedents_fields
# --------------------------------------------------------------------------------------------- #


def test_precedents_fields_absent_without_marker() -> None:
    assert precedents_fields("no marker here\nNEXT: human") == {}


def test_precedents_fields_copy_an_ok_marker() -> None:
    assert precedents_fields("body\n" + _ok_marker()) == {
        "precedents_state": "ok",
        "precedents_hash": _SET,
        "precedents_injected_hash": _INJ,
    }


def test_precedents_fields_non_ok_marker_carries_the_state_only() -> None:
    marker = render_precedents_marker(FetchState.NO_SOURCE, None, None)
    assert precedents_fields("body\n" + marker) == {"precedents_state": "no_source"}


# --------------------------------------------------------------------------------------------- #
# build_operator_work_material
# --------------------------------------------------------------------------------------------- #


def test_operator_work_material_carries_the_full_task_and_the_marker() -> None:
    out = build_operator_work_material("msg-9", _human_task_head(_LONG_TASK, _ok_marker()))
    assert out == {
        "material": {
            "head_msg_id": "msg-9",
            "parked_lane": "operator_work",
            "operator_task": _LONG_TASK,
            "precedents_state": "ok",
            "precedents_hash": _SET,
            "precedents_injected_hash": _INJ,
        }
    }
    # More than magickit's 500: still sent whole (no truncation, no excerpt; rev.3 Obj-2-2).
    assert len(out["material"]["operator_task"]) > 500


def test_operator_work_material_trims_only_surrounding_whitespace() -> None:
    out = build_operator_work_material("msg-9", _human_task_head("  press  the button  "))
    assert out["material"]["operator_task"] == "press  the button"


def test_operator_work_material_without_marker_has_no_precedents_key() -> None:
    out = build_operator_work_material("msg-9", _human_task_head("press the button"))
    material = out["material"]
    assert set(material) == {"head_msg_id", "parked_lane", "operator_task"}
    assert not any(k in material for k in PRECEDENTS_KEYS)


def test_head_that_is_not_operator_work_gives_no_material() -> None:
    out = build_operator_work_material("msg-9", "Which design?\n\nTIER-C: goal\nNEXT: human\n")
    assert out == {"material": None, "skip": "lane=decision"}


def test_no_head_gives_no_material() -> None:
    assert build_operator_work_material("", _human_task_head("x")) == {
        "material": None,
        "skip": "no_head",
    }


# --------------------------------------------------------------------------------------------- #
# scripts/operator_work_material.py
# --------------------------------------------------------------------------------------------- #


def test_script_prints_one_ascii_json_line(capsys: pytest.CaptureFixture[str]) -> None:
    task = "本番ホストで手作業の移行を実行する"
    rc = _CLI.main(
        ["--project", "p", "--thread-id", "T-op"],
        fetcher=_fetch_of(_human_task_head(task, _ok_marker())),
    )
    assert rc == 0
    out = capsys.readouterr().out
    assert out.isascii()
    row = json.loads(out)
    assert row["material"]["operator_task"] == task
    assert row["material"]["head_msg_id"] == "msg-9"
    assert row["material"]["precedents_state"] == "ok"


def test_script_reads_the_uncapped_head(capsys: pytest.CaptureFixture[str]) -> None:
    # The task line sits at the end of a long body; a capped body would lose it.
    head = "y" * 9000 + "\n\n" + _human_task_head("press the button")
    rc = _CLI.main(["--project", "p", "--thread-id", "T-op"], fetcher=_fetch_of(head))
    assert rc == 0
    assert json.loads(capsys.readouterr().out)["material"]["operator_task"] == "press the button"


def test_script_fetch_failure_exits_one(capsys: pytest.CaptureFixture[str]) -> None:
    async def failing(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        raise RuntimeError("down")

    rc = _CLI.main(["--project", "p", "--thread-id", "T-op"], fetcher=failing)
    captured = capsys.readouterr()
    assert rc == 1
    assert captured.out == ""
    assert "thread unreadable: RuntimeError: down" in captured.err


def test_script_empty_thread_is_a_skip(capsys: pytest.CaptureFixture[str]) -> None:
    async def empty(project: str, thread_id: str, count: int, body_cap: int) -> TailFetchResult:
        return (), 0, 0, False, None

    rc = _CLI.main(["--project", "p", "--thread-id", "T-op"], fetcher=empty)
    assert rc == 0
    assert json.loads(capsys.readouterr().out) == {"material": None, "skip": "no_head"}


# --------------------------------------------------------------------------------------------- #
# composer CLI --precedents-fields
# --------------------------------------------------------------------------------------------- #


def _run_cli(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    head_body: str,
    *extra_args: str,
) -> str:
    from spirrow_mindwire.decision_request import cli as cli_mod

    monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", _fetch_of(head_body, "msg-2"))
    # Keep the CLI-owned rules / spawn keys deterministic: they are not what is tested here.
    monkeypatch.setattr(cli_mod, "_rules_hash_extras", lambda: {"rules_hash_error": "x"})
    monkeypatch.setattr(cli_mod, "_spawn_blocked_extras", lambda: {"spawn_blocked_error": "x"})
    payload = _tdr.TestCliClaudeCodeBackend()._payload()
    monkeypatch.setattr("sys.stdin", StringIO(json.dumps(payload)))
    rc = main(["--backend", "stub", "--tail", "3", "--body-cap", "4000", *extra_args])
    assert rc == 0
    return capsys.readouterr().out


def test_cli_with_flag_copies_the_head_marker(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    head = "Which design?\n\nTIER-C: goal\nNEXT: human\n\n" + _ok_marker()
    extras = json.loads(_run_cli(monkeypatch, capsys, head, "--precedents-fields"))["extras"]
    assert extras["precedents_state"] == "ok"
    assert extras["precedents_hash"] == _SET
    assert extras["precedents_injected_hash"] == _INJ


def test_cli_with_flag_and_no_marker_sends_no_precedents_key(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    head = "Which design?\n\nTIER-C: goal\nNEXT: human\n"
    extras = json.loads(_run_cli(monkeypatch, capsys, head, "--precedents-fields"))["extras"]
    assert not any(k in extras for k in PRECEDENTS_KEYS)


def test_cli_without_flag_is_unchanged(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    head = "Which design?\n\nTIER-C: goal\nNEXT: human\n"
    without_marker = _run_cli(monkeypatch, capsys, head)
    with_marker = _run_cli(monkeypatch, capsys, head + "\n" + _ok_marker())
    # Off: the marker on the head changes nothing in the envelope, key for key.
    a = json.loads(without_marker)
    b = json.loads(with_marker)
    assert not any(k in b["extras"] for k in PRECEDENTS_KEYS)
    a["extras"].pop("tail_chars")
    b["extras"].pop("tail_chars")
    assert a["extras"] == b["extras"]
