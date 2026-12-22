"""The internal operator_end half of T-session-board-operator-end-cli (design v3 msg-12832).

D-5 of v1 msg-12828 as revised by v2 msg-12830 (Obj-1-4 / Obj-1-5) and v3 (Obj-2-1 / Obj-2-3).
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import copy
import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from test_session_board_without_record import (
    BOOT_THEN,
    PROJECT,
    UUID,
    SpyBoard,
    _checks,
    _row,
)

import spirrow_mindwire
from spirrow_mindwire import session_board_operator_end as operator_end_module
from spirrow_mindwire import session_board_recover as sbr
from spirrow_mindwire.conductor import session_board as session_board_module
from spirrow_mindwire.conductor.session_board import TOOL_LIST, SessionBoard
from spirrow_mindwire.conductor.session_claim_store import ClaimStore
from spirrow_mindwire.session_board_operator_end import (
    EXIT_FAILED,
    EXIT_OK,
    EXIT_REFUSED,
    OUTCOME_ALREADY_ENDED,
    OUTCOME_CLOSED,
    OUTCOME_FAILED,
    OUTCOME_REFUSED,
    SESSION_NOT_FOUND_CODE,
    RelayResponse,
    classify,
    operator_end_row,
    ruling_is_well_formed,
)
from spirrow_mindwire.session_board_without_record import DryRunChecks, dry_run

RULING = "spirrow-mindwire/msg-12345"
USER = "operator"


def _canon(value: Any) -> str:
    """The comparison of v3 Obj-2-1: key order is not part of the contract, JSON types are."""
    return json.dumps(value, sort_keys=True, allow_nan=False)


class RelaySpy:
    """An injected relay: records each call's arguments as sent, answers ``response``."""

    def __init__(self, response: RelayResponse | BaseException) -> None:
        self.response = response
        self.calls: list[dict[str, Any]] = []
        self.sent_canon: list[str] = []

    async def __call__(self, arguments: dict[str, Any]) -> RelayResponse:
        self.calls.append(arguments)
        self.sent_canon.append(_canon(arguments["evidence"]))
        if isinstance(self.response, BaseException):
            raise self.response
        return self.response


def _run(
    tmp_path: Path,
    relay: RelaySpy,
    *,
    board: SpyBoard | None = None,
    checks: DryRunChecks | None = None,
    ruling: str | None = RULING,
) -> tuple[int, dict[str, Any], SpyBoard]:
    board = board if board is not None else SpyBoard([_row()])
    code, payload = asyncio.run(
        operator_end_row(
            board,
            project=PROJECT,
            uuid=UUID,
            state_dir=tmp_path,
            checks=checks if checks is not None else _checks(tmp_path),
            ruling=ruling,
            claimed_os_user=USER,
            relay_call=relay,
        )
    )
    return code, payload, board


ENDED = RelayResponse(status=200, result="ended", audit_id="a-1")


# --- D-2: the evidence ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "checks_over",
    [
        {"naming": [42]},  # a process still names the uuid
        {"current": BOOT_THEN},  # same boot: run_ended unproven
        {"threads": {"T-x"}},  # a lease on the thread
    ],
)
def test_evidence_not_holding_never_calls_the_relay(
    tmp_path: Path, checks_over: dict[str, Any]
) -> None:
    relay = RelaySpy(ENDED)
    code, payload, board = _run(tmp_path, relay, checks=_checks(tmp_path, **checks_over))
    assert relay.calls == []
    assert (code, payload["outcome"], payload["relay_called"]) == (
        EXIT_REFUSED,
        OUTCOME_REFUSED,
        False,
    )
    assert payload["evidence"]["would_close"] is False
    assert [name for name, _ in board.calls] == [TOOL_LIST]


def test_board_unreadable_never_calls_the_relay(tmp_path: Path) -> None:
    relay = RelaySpy(ENDED)
    code, payload, _ = _run(tmp_path, relay, board=SpyBoard(None, fail=True))
    assert relay.calls == [] and code == EXIT_REFUSED
    assert payload["evidence"]["evidence"]["row_open"]["holds"] is False


def test_sent_evidence_is_the_dry_run_report(tmp_path: Path) -> None:
    """The evidence sent equals, as JSON, an independent dry-run of the same inputs, kept as a
    string before the call (v3 Obj-2-1); the json line carries the same."""
    expected = _canon(
        asyncio.run(
            dry_run(
                SpyBoard([_row()]),
                project=PROJECT,
                uuid=UUID,
                state_dir=tmp_path,
                checks=_checks(tmp_path),
            )
        )
    )
    relay = RelaySpy(ENDED)
    code, payload, _ = _run(tmp_path, relay)
    assert code == EXIT_OK
    assert len(relay.calls) == 1
    assert relay.sent_canon == [expected]
    assert _canon(payload["evidence"]) == expected
    assert json.loads(expected)["would_close"] is True


def test_comparison_catches_a_boolean_turned_number(tmp_path: Path) -> None:
    """The negative case of v3 Obj-2-1: ``would_close: 1`` passes ``==`` but not the comparison."""
    report = asyncio.run(
        dry_run(
            SpyBoard([_row()]),
            project=PROJECT,
            uuid=UUID,
            state_dir=tmp_path,
            checks=_checks(tmp_path),
        )
    )
    expected = _canon(report)
    tampered = copy.deepcopy(report)
    tampered["would_close"] = 1
    assert tampered == report  # Python's == cannot tell
    assert _canon(tampered) != expected


def _patched_dry_run(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    mutate: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    """Replace the module's ``dry_run`` with the real one's report, passed through ``mutate``."""
    real = asyncio.run(
        dry_run(
            SpyBoard([_row()]),
            project=PROJECT,
            uuid=UUID,
            state_dir=tmp_path,
            checks=_checks(tmp_path),
        )
    )
    assert real["would_close"] is True

    async def fake(*_a: Any, **_k: Any) -> dict[str, Any]:
        return mutate(copy.deepcopy(real))

    monkeypatch.setattr(operator_end_module, "dry_run", fake)


def test_would_close_must_be_literal_true(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """``would_close: 1`` is not ``true``: refused, the relay never called (gate round 1 Obj-2)."""

    def to_one(report: dict[str, Any]) -> dict[str, Any]:
        report["would_close"] = 1
        return report

    _patched_dry_run(monkeypatch, tmp_path, to_one)
    relay = RelaySpy(ENDED)
    code, payload, _ = _run(tmp_path, relay)
    assert relay.calls == []
    assert (code, payload["outcome"], payload["relay_called"]) == (
        EXIT_REFUSED,
        OUTCOME_REFUSED,
        False,
    )


def test_unserialisable_evidence_is_failed_without_relay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Otherwise-positive evidence carrying NaN fails closed before the relay (allow_nan=False)."""

    def add_nan(report: dict[str, Any]) -> dict[str, Any]:
        report["evidence"]["no_process"]["nan"] = float("nan")
        return report

    _patched_dry_run(monkeypatch, tmp_path, add_nan)
    relay = RelaySpy(ENDED)
    code, payload, _ = _run(tmp_path, relay)
    assert relay.calls == []
    assert (code, payload["outcome"], payload["relay_called"]) == (
        EXIT_FAILED,
        OUTCOME_FAILED,
        False,
    )
    assert payload["evidence"] is None
    assert payload["detail"] == "dry-run failed: ValueError"


def test_dry_run_exception_is_failed_without_disclosure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_a: Any, **_k: Any) -> dict[str, Any]:
        raise RuntimeError("secret dry-run text")

    monkeypatch.setattr(operator_end_module, "dry_run", boom)
    relay = RelaySpy(ENDED)
    code, payload, _ = _run(tmp_path, relay)
    assert relay.calls == []
    assert (code, payload["outcome"], payload["relay_called"]) == (
        EXIT_FAILED,
        OUTCOME_FAILED,
        False,
    )
    assert payload["detail"] == "dry-run failed: RuntimeError"
    assert "secret dry-run text" not in json.dumps(payload)


def test_no_principal_is_sent(tmp_path: Path) -> None:
    relay = RelaySpy(ENDED)
    _run(tmp_path, relay)
    (arguments,) = relay.calls
    assert set(arguments) == {"uuid", "evidence", "ruling", "claimed_os_user"}
    assert "authenticated_principal" not in arguments
    assert (arguments["uuid"], arguments["ruling"], arguments["claimed_os_user"]) == (
        UUID,
        RULING,
        USER,
    )


# --- the Conclair contract fixture (v2 Obj-1-6, v3 Obj-2-2) -----------------------------------

#: A verbatim copy of spirrow-conclair 55cc79e0bfb406469abe9c8b98b997180361ecc9
#: ``tests/data/operator_end/pr_b_dry_run_would_close.json``, read here, never across repos.
CONCLAIR_FIXTURE = (
    Path(__file__).parent
    / "data"
    / "operator_end"
    / "conclair_55cc79e_pr_b_dry_run_would_close.json"
)


def _shape(value: Any) -> Any:
    """Keys at every depth, with each leaf's JSON type (``null`` / bool / number / string)."""
    if isinstance(value, dict):
        return {key: _shape(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_shape(item) for item in value]
    if value is None or isinstance(value, bool):
        return repr(value) if value is None else "bool"
    if isinstance(value, (int, float)):
        return "number"
    return type(value).__name__


def test_dry_run_keeps_the_shape_conclair_55cc79e_was_built_on(tmp_path: Path) -> None:
    """``dry_run()`` on the fixture's own inputs has the fixture's keys and leaf types, nested.

    What this detects: MindWire's ``dry_run()`` output drifting away from the contract as
    spirrow-conclair 55cc79e captured it. What it does not detect: a later change on the
    Conclair side alone; the copy here does not follow it (v3 Obj-2-2, no automatic sync)."""
    fixture = json.loads(CONCLAIR_FIXTURE.read_text(encoding="utf-8"))
    assert fixture["row"]["cc_session_uuid"] == UUID
    assert fixture["row"]["project"] == PROJECT
    report = asyncio.run(
        dry_run(
            SpyBoard([_row()]),
            project=PROJECT,
            uuid=UUID,
            state_dir=tmp_path,
            checks=_checks(tmp_path),
        )
    )
    assert _shape(json.loads(_canon(report))) == _shape(fixture["dry_run_json"])
    assert report["would_close"] is True


# --- D-1: the ruling --------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("ruling", "ok"),
    [
        ("spirrow-mindwire/msg-1", True),
        ("spirrow-conclair/msg-195", True),
        (None, False),
        ("", False),
        ("msg-195", False),
        ("spirrow-mindwire/msg-0", False),
        ("spirrow-mindwire/msg-12a", False),
        ("Spirrow/msg-1", False),
        ("spirrow-mindwire/msg-1\n", False),
        ("a/b/msg-1", False),
    ],
)
def test_ruling_form(ruling: str | None, ok: bool) -> None:
    assert ruling_is_well_formed(ruling) is ok


@pytest.mark.parametrize("ruling", [None, "msg-1", "x/msg-0"])
def test_bad_ruling_runs_nothing(tmp_path: Path, ruling: str | None) -> None:
    relay = RelaySpy(ENDED)
    code, payload, board = _run(tmp_path, relay, ruling=ruling)
    assert (code, payload["outcome"]) == (EXIT_REFUSED, OUTCOME_REFUSED)
    assert relay.calls == [] and board.calls == []


# --- D-4: the classification ------------------------------------------------------------------


def _err(status: int, error_type: str, **details: Any) -> RelayResponse:
    return RelayResponse(status=status, error_type=error_type, details=details)


@pytest.mark.parametrize(
    ("response", "outcome", "exit_code"),
    [
        (RelayResponse(status=200, result="ended", audit_id="a"), OUTCOME_CLOSED, EXIT_OK),
        (RelayResponse(status=200, result="already_ended"), OUTCOME_ALREADY_ENDED, EXIT_OK),
        (RelayResponse(status=200, result="weird"), OUTCOME_FAILED, EXIT_FAILED),
        (RelayResponse(status=200), OUTCOME_FAILED, EXIT_FAILED),
        (
            _err(404, "NotFound", code=SESSION_NOT_FOUND_CODE, cc_session_uuid=UUID),
            OUTCOME_REFUSED,
            EXIT_REFUSED,
        ),
        (_err(403, "OperatorEndNotAllowed"), OUTCOME_REFUSED, EXIT_REFUSED),
        (_err(403, "Forbidden", code="peer_unverified"), OUTCOME_REFUSED, EXIT_REFUSED),
        (_err(403, "Forbidden", code="startup_unchecked"), OUTCOME_REFUSED, EXIT_REFUSED),
        (_err(409, "Conflict", code="not_loop"), OUTCOME_REFUSED, EXIT_REFUSED),
        (_err(422, "Invalid", code="evidence_unstorable"), OUTCOME_REFUSED, EXIT_REFUSED),
        (_err(500, "Internal"), OUTCOME_FAILED, EXIT_FAILED),
        (_err(401, "Unauthorized"), OUTCOME_FAILED, EXIT_FAILED),
    ],
)
def test_classification_table(
    tmp_path: Path, response: RelayResponse, outcome: str, exit_code: int
) -> None:
    relay = RelaySpy(response)
    code, payload, _ = _run(tmp_path, relay)
    assert (payload["outcome"], code, payload["exit"]) == (outcome, exit_code, exit_code)
    # What was seen is in the line, unprocessed (v2 Obj-1-2).
    assert (payload["status"], payload["error_type"], payload["details"]) == (
        response.status,
        response.error_type,
        response.details,
    )
    assert payload["ruling"] == RULING


def test_refusal_passes_the_code_through(tmp_path: Path) -> None:
    _, _, detail = classify(_err(403, "Forbidden", code="peer_unverified"), UUID)
    assert "peer_unverified" in detail
    _, _, detail = classify(_err(403, "OperatorEndNotAllowed"), UUID)
    assert "OperatorEndNotAllowed" in detail


@pytest.mark.parametrize(
    "response",
    [
        _err(404, "NotFound"),  # no code
        _err(404, "NotFound", code=SESSION_NOT_FOUND_CODE),  # no uuid
        _err(404, "NotFound", code=SESSION_NOT_FOUND_CODE, cc_session_uuid="other"),
        _err(404, "NotFound", code="something_else", cc_session_uuid=UUID),
        RelayResponse(status=404, details="Not Found"),  # FastAPI's default shape
        RelayResponse(status=404),
    ],
)
def test_404_needs_code_and_uuid(response: RelayResponse) -> None:
    outcome, code, detail = classify(response, UUID)
    assert (outcome, code) == (OUTCOME_FAILED, EXIT_FAILED)
    assert detail == (
        "404 without matching session-not-found code and uuid: session absence not established"
    )


def test_relay_exception_is_failed(tmp_path: Path) -> None:
    code, payload, _ = _run(tmp_path, RelaySpy(RuntimeError("secret text")))
    assert (code, payload["outcome"]) == (EXIT_FAILED, OUTCOME_FAILED)
    assert "secret text" not in json.dumps(payload)


# --- never a claim-store write or a declare_end (v2 Obj-1-4) ----------------------------------


_OUTCOMES: list[RelayResponse | BaseException] = [
    ENDED,
    RelayResponse(status=200, result="already_ended"),
    _err(404, "NotFound", code=SESSION_NOT_FOUND_CODE, cc_session_uuid=UUID),
    _err(404, "NotFound"),
    _err(403, "OperatorEndNotAllowed"),
    _err(422, "Invalid", code="evidence_shape"),
    _err(500, "Internal"),
    RuntimeError("down"),
]


@pytest.mark.parametrize("response", _OUTCOMES)
def test_no_outcome_writes_the_claim_store_or_declares_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response: RelayResponse | BaseException
) -> None:
    touched: list[str] = []

    def spy(name: str) -> Any:
        def record(*_a: Any, **_k: Any) -> Any:
            touched.append(name)
            raise AssertionError(name)

        return record

    monkeypatch.setattr(ClaimStore, "write", spy("ClaimStore.write"))
    monkeypatch.setattr(ClaimStore, "delete", spy("ClaimStore.delete"))
    monkeypatch.setattr(session_board_module, "declare_end", spy("declare_end"))
    monkeypatch.setattr(SessionBoard, "end", spy("SessionBoard.end"))
    _, _, board = _run(tmp_path, RelaySpy(response))
    assert touched == []
    assert [name for name, _ in board.calls] == [TOOL_LIST]


# --- the public CLI is not changed yet (v2 Obj-1-3) -------------------------------------------


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="command")
    sbr.add_parser(sub)
    return parser


@pytest.mark.parametrize(
    "argv",
    [
        ["--without-claim-record", "--close", "--project", "p", "--uuid", UUID],
        ["--list-open", "--close", "--project", "p"],
        ["--without-claim-record", "--project", "p", "--uuid", UUID, "--ruling", RULING],
    ],
)
def test_public_cli_has_no_close_yet(tmp_path: Path, argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        _parser().parse_args(["session-board-recover", "--state-dir", str(tmp_path), *argv])
    assert exc.value.code == 2


def _imports_of(tree: ast.AST) -> list[str]:
    """Module names a file imports: ``import``/``from`` statements, and the string literal given
    to ``importlib.import_module`` / ``__import__``. Comments and docstrings are not imports."""
    names: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names += [alias.name for alias in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            names.append(base)
            names += [f"{base}.{alias.name}" if base else alias.name for alias in node.names]
        elif isinstance(node, ast.Call):
            func = node.func
            fname = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            if fname in {"import_module", "__import__"} and node.args:
                arg = node.args[0]
                if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                    names.append(arg.value)
    return names


def _names_operator_end(name: str) -> bool:
    """True when a dotted import name has ``session_board_operator_end`` as a whole component, so
    ``session_board_operator_end_metrics`` is not mistaken for it (gate round 2 advisory)."""
    return "session_board_operator_end" in name.split(".")


def test_import_scan_ignores_prose_and_sees_imports() -> None:
    prose = ast.parse('"""mentions session_board_operator_end"""\n# session_board_operator_end\n')
    assert not any(_names_operator_end(n) for n in _imports_of(prose))
    for code in (
        "from . import session_board_operator_end_metrics",
        "import spirrow_mindwire.session_board_operator_end_metrics",
        "from .session_board_operator_end_x import y",
    ):
        assert not any(_names_operator_end(n) for n in _imports_of(ast.parse(code)))
    for code in (
        "from .session_board_operator_end import operator_end_row",
        "from . import session_board_operator_end",
        "import spirrow_mindwire.session_board_operator_end",
        "importlib.import_module('spirrow_mindwire.session_board_operator_end')",
    ):
        assert any(_names_operator_end(n) for n in _imports_of(ast.parse(code)))


def test_nothing_public_reaches_operator_end_row() -> None:
    """Until the relay contract lands, no package module imports :mod:`.session_board_operator_end`
    (gate round 1 Obj-3: imports, not text). A name built at run time escapes this scan."""
    src = Path(spirrow_mindwire.__file__).parent
    users = [
        p.relative_to(src).as_posix()
        for p in src.rglob("*.py")
        if p.name != "session_board_operator_end.py"
        and any(
            _names_operator_end(name)
            for name in _imports_of(ast.parse(p.read_text(encoding="utf-8")))
        )
    ]
    assert users == []
