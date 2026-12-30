"""PR-3 of T-discretion-precedents-inject-into-role-turns: the operator-work PUT fields and the
precedents keys the composer CLI copies off the head it read.

Design: rev.1 D-3 / D-6 (Bohr msg-11551), rev.2 D-3 (msg-11553), rev.3 Obj-2-2 (msg-11555),
magickit A-6 as relayed in msg-11771, Einstein go msg-11983. The wrapper half (switch, what goes on
the wire, how a refusal is recorded) is pinned in tests/Test-DecisionComposerWiring.ps1.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from io import StringIO
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.decision_request import cli as cli_mod
from spirrow_mindwire.decision_request import operator_material as om
from spirrow_mindwire.decision_request.cli import TailFetcher, TailFetchResult
from spirrow_mindwire.decision_request.value_objects import ThreadTailMessage
from spirrow_mindwire.precedents import (
    FetchState,
    parse_precedents_marker,
    render_precedents_marker,
)

_SET = "a" * 64
_INJ = "b" * 64
_SET_PV1 = "pv1:" + "c" * 64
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
        # The fake caps on its own, far below ``body_cap``, so the capped body (which has lost the
        # task line) and the raw one differ, and only the raw one can be the answer (PR #730 gate
        # round 1, Obj-1-5).
        capped = long_body[:100]
        msg = ThreadTailMessage(msg_id="msg-9", author="Bohr", body=capped)
        return (msg,), 5, len(capped), True, long_body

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


@pytest.mark.parametrize("key", ["PRECEDENTS_HASH", "Precedents_Hash", "precedents_STATE"])
@pytest.mark.parametrize("with_marker", [False, True])
def test_cli_composer_precedents_keys_dropped_any_case(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    key: str,
    with_marker: bool,
) -> None:
    # PR #730 gate round 1, Obj-1-3: the wrapper reads extras with PowerShell, whose property
    # lookup ignores case, so a composer alias in any case must not survive next to (or instead
    # of) the head's own marker keys.
    original = cli_mod._build_composer

    def build(backend: str, identity: str, **kwargs: object) -> object:
        composer = original(backend, identity, **kwargs)  # type: ignore[arg-type]
        composer.last_extras = {key: "pv1:" + "f" * 64}  # type: ignore[attr-defined]
        return composer

    monkeypatch.setattr(cli_mod, "_build_composer", build)
    body = "q\nNEXT: human" + ("\n" + _OK_MARKER if with_marker else "")
    extras = _cli_extras(monkeypatch, capsys, _fetch_of(body))
    assert [k for k in extras if k.casefold().startswith("precedents")] == (
        ["precedents_state", "precedents_hash", "precedents_injected_hash"] if with_marker else []
    )
    if with_marker:
        assert extras["precedents_hash"] == _SET


# --------------------------------------------------------------------------- #
# End to end: a real marker, both Python extraction paths, the wrapper's own parsing and
# validation (PR #730 gate round 1, Obj-1-2 and Obj-1-4).
# --------------------------------------------------------------------------- #

_WRAPPER = Path(__file__).resolve().parents[1] / "deploy" / "run-conductor-scheduled.ps1"
_PWSH = shutil.which("pwsh")

# Lifts the wrapper's own functions (by AST, as tests/Test-DecisionComposerWiring.ps1 does) and
# runs the lookup parser and the precedents_hash validation on the JSON given on stdin.
_PS_HARNESS = r"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:OPMAT_WRAPPER, [ref]$null, [ref]$null)
$fns = $ast.FindAll({
    param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] }, $true)
$lift = 'Get-EnvelopeField', 'Get-PrecedentsHashField', 'ConvertFrom-OperatorMaterialJson'
foreach ($name in $lift) {
    $fn = $fns | Where-Object { $_.Name -eq $name } | Select-Object -First 1
    Invoke-Expression $fn.Extent.Text
}
$text = [Console]::In.ReadToEnd()
if ($env:OPMAT_PATH -eq 'operator') {
    $carrier = (ConvertFrom-OperatorMaterialJson -Text $text).fields
}
else { $carrier = ($text | ConvertFrom-Json).extras }
$prec = Get-PrecedentsHashField -Fields $carrier
$task = Get-EnvelopeField -Object $carrier -Name 'operator_task'
$out = @{ hash = $prec.hash; note = $prec.note; task = "$task" }
[Console]::Out.Write(($out | ConvertTo-Json -Compress -EscapeHandling EscapeNonAscii))
"""


def _wrapper_reads(path: str, stdout_json: str) -> dict[str, Any]:
    assert _PWSH is not None
    proc = subprocess.run(
        [_PWSH, "-NoProfile", "-NonInteractive", "-Command", _PS_HARNESS],
        input=stdout_json,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "OPMAT_WRAPPER": str(_WRAPPER), "OPMAT_PATH": path},
        check=True,
    )
    result: dict[str, Any] = json.loads(proc.stdout)
    return result


def test_pv1_hash_travels_in_a_marker() -> None:
    # PR-4 D4-2 (flipped from PR-3's ``test_pv1_hash_cannot_travel_in_a_marker_today``): the
    # marker now carries the set hash in magickit B-6's ``pv1:`` form; the injected hash (the
    # snapshot key) stays mindwire's bare hex.
    marker = parse_precedents_marker(render_precedents_marker(FetchState.OK, _SET_PV1, _INJ))
    assert marker is not None and marker.set_hash == _SET_PV1 and marker.injected_hash == _INJ
    # A pv1 injected hash is still not a marker: only the set hash may carry the prefix.
    assert parse_precedents_marker(render_precedents_marker(FetchState.OK, _SET, _SET_PV1)) is None


@pytest.mark.skipif(_PWSH is None, reason="pwsh not installed")
def test_real_pv1_marker_end_to_end_both_paths_sent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # PR-4 D4-2: a real ``ok`` marker with the pv1 set hash goes through rendering, parsing,
    # BOTH Python extraction paths and the wrapper's validation, and is sent.
    body = _human_task_body(marker=render_precedents_marker(FetchState.OK, _SET_PV1, _INJ))

    monkeypatch.setattr(om, "DEFAULT_HEAD_FETCHER", _head_fetcher(("msg-9", body)))
    assert om.main(["--project", "p", "--thread-id", "T-op"]) == 0
    op = _wrapper_reads("operator", capsys.readouterr().out)

    monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", _fetch_of(body))
    extras = _cli_extras(monkeypatch, capsys, _fetch_of(body))
    assert extras["precedents_hash"] == _SET_PV1
    dec = _wrapper_reads("decision", json.dumps({"extras": extras}))

    for got in (op, dec):
        assert got["hash"] == _SET_PV1
        assert got["note"] == "precedents_hash=sent"
    assert op["task"] == _TASK


@pytest.mark.skipif(_PWSH is None, reason="pwsh not installed")
def test_old_bare_marker_end_to_end_both_paths_withheld_locally(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # PR-4 D4-2: an old marker carrying mindwire's bare hash (every PR-3-era post, and any
    # source that is not magickit) is still read, goes through rendering, parsing, BOTH Python
    # extraction paths and the wrapper's validation, and comes out withheld with a ``local``
    # note (never sent, never a magickit 400).
    body = _human_task_body(marker=_OK_MARKER)

    monkeypatch.setattr(om, "DEFAULT_HEAD_FETCHER", _head_fetcher(("msg-9", body)))
    assert om.main(["--project", "p", "--thread-id", "T-op"]) == 0
    op = _wrapper_reads("operator", capsys.readouterr().out)

    monkeypatch.setattr(cli_mod, "DEFAULT_TAIL_FETCHER", _fetch_of(body))
    extras = _cli_extras(monkeypatch, capsys, _fetch_of(body))
    assert extras["precedents_hash"] == _SET
    dec = _wrapper_reads("decision", json.dumps({"extras": extras}))

    for got in (op, dec):
        assert got["hash"] is None
        assert got["note"].startswith("precedents_hash=withheld (local: ")
    assert op["task"] == _TASK


@pytest.mark.skipif(_PWSH is None, reason="pwsh not installed")
@pytest.mark.parametrize(
    "task", ["2026-12-22T09:00:00Z", "2026-12-22", "2026-12-22T09:00:00+09:00"]
)
def test_iso_timestamp_task_reaches_the_wrapper_verbatim(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], task: str
) -> None:
    # PR #730 gate round 1, Obj-1-2: pwsh's default JSON reader turns an ISO string into a
    # [datetime]; the lookup parser must hand back the text the head carries.
    monkeypatch.setattr(
        om, "DEFAULT_HEAD_FETCHER", _head_fetcher(("msg-9", _human_task_body(task)))
    )
    assert om.main(["--project", "p", "--thread-id", "T-op"]) == 0
    assert _wrapper_reads("operator", capsys.readouterr().out)["task"] == task
