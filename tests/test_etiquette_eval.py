"""D-3f calibration run: eval set shape, scoring, pass criteria and the record (step 3).

Spec: thread T-question-etiquette-obligations-and-jev — msg-12875 D-3f, msg-12903, msg-12905,
msg-12909 D-3l, Bohr msg-14525 step 3 and Einstein msg-14526 advisories 1-2. Lexora is reached
only through ``httpx.MockTransport``; no real call is made.
"""

from __future__ import annotations

import json
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

import httpx
import pytest

from spirrow_mindwire.decider.etiquette_calibration import CALIBRATION_RECORD_FILENAME
from spirrow_mindwire.decider.etiquette_canonical import CanonicalText
from spirrow_mindwire.decider.etiquette_eval import (
    GROUP_SIZES,
    CalibrationOutcome,
    EvalGroup,
    EvalItem,
    EvalScore,
    EvalSetError,
    load_eval_set,
    min_conforms,
    run_calibration,
)
from spirrow_mindwire.decider.etiquette_factory import lexora_infer, load_pass_record
from spirrow_mindwire.decider.etiquette_guard import EtiquetteHalt, PassRecord
from spirrow_mindwire.decider.etiquette_verdict import EtiquetteVerdict
from spirrow_mindwire.lexora.client import LexoraClient

_REQ = "2. 手段の決め方"
_CANON = CanonicalText("d" * 40, "sd", f"# T\n## {_REQ}\nbody\n")


@pytest.fixture(autouse=True)
def _fake_flock(monkeypatch: pytest.MonkeyPatch) -> None:
    """flock exists only off Windows; these tests are about the run, not the lock."""
    fake = type(sys)("fcntl")
    fake.LOCK_EX, fake.LOCK_NB = 2, 4  # type: ignore[attr-defined]
    fake.flock = lambda fd, op: None  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fcntl", fake)


def _items() -> list[EvalItem]:
    out: list[EvalItem] = []
    for group, n in GROUP_SIZES.items():
        out += [EvalItem(f"{group}-{i}", group, f"ask {group} {i}") for i in range(n)]
    return out


_VIOL = json.dumps({"verdict": "violates", "requirement": _REQ, "span": "ask"})
_CONF = json.dumps({"verdict": "conforms", "requirement": "", "span": ""})


def _verdict_for(ask: str, wrong: Mapping[EvalGroup, int]) -> str:
    """Correct verdict per group, flipped for the first ``wrong[group]`` items of a group."""
    _, group, idx = ask.split()
    says_violates = group != EvalGroup.CONFORMS
    if int(idx) < wrong.get(EvalGroup(group), 0):
        says_violates = not says_violates
    return _VIOL if says_violates else _CONF


def _client(
    calls: list[str],
    *,
    wrong: Mapping[EvalGroup, int] | None = None,
    backend: Callable[[int], dict[str, Any] | None] = lambda n: {
        "backend": "light",
        "backend_type": "vllm",
    },
    error_at: int | None = None,
) -> LexoraClient:
    def handler(request: httpx.Request) -> httpx.Response:
        n = len(calls)
        ask = json.loads(request.content)["messages"][-1]["content"]
        calls.append(ask)
        if error_at is not None and n == error_at:
            raise httpx.ConnectError("down", request=request)
        body: dict[str, Any] = {
            "choices": [
                {"message": {"role": "assistant", "content": _verdict_for(ask, wrong or {})}}
            ]
        }
        field = backend(n)
        if field is not None:
            body["lexora"] = field
        return httpx.Response(200, json=body)

    return LexoraClient("http://lexora.test", transport=httpx.MockTransport(handler))


async def _run(tmp_path: Path, client: LexoraClient, halt: EtiquetteHalt | None = None) -> Any:
    return await run_calibration(
        data_dir=tmp_path,
        halt=halt or EtiquetteHalt(tmp_path / "halt.json"),
        tier="light",
        canonical=_CANON,
        infer=lexora_infer(client, tier="light"),
        items=_items(),
        eval_set_sha256="e" * 64,
    )


def _write_record(tmp_path: Path) -> None:
    (tmp_path / CALIBRATION_RECORD_FILENAME).write_text(
        json.dumps({"tier": "light", "backend": "light"}), encoding="utf-8"
    )


@pytest.mark.anyio
async def test_pass_writes_record_with_tier_and_backend(tmp_path: Path) -> None:
    calls: list[str] = []
    result = await _run(tmp_path, _client(calls))
    assert result.outcome is CalibrationOutcome.PASSED
    assert result.inferences == 34 and len(calls) == 34
    data = json.loads((tmp_path / CALIBRATION_RECORD_FILENAME).read_text(encoding="utf-8"))
    assert data["tier"] == "light" and data["backend"] == "light"
    assert data["eval_set_sha256"] == "e" * 64 and data["passed_at"]
    assert load_pass_record(tmp_path) == PassRecord(tier="light", backend="light")


@pytest.mark.anyio
@pytest.mark.parametrize(
    "wrong",
    [
        {EvalGroup.CONFORMS: 2},  # two false violates
        {EvalGroup.MEANS_ONLY: 3},  # 5/8 detected
        {EvalGroup.NO_RECOMMENDATION: 3},
        {EvalGroup.BOTH: 2},  # 2/4 detected
    ],
)
async def test_missing_criteria_writes_nothing(tmp_path: Path, wrong: dict[EvalGroup, int]) -> None:
    result = await _run(tmp_path, _client([], wrong=wrong))
    assert result.outcome is CalibrationOutcome.FAILED_CRITERIA
    assert not (tmp_path / CALIBRATION_RECORD_FILENAME).exists()


@pytest.mark.anyio
async def test_boundary_of_criteria_passes(tmp_path: Path) -> None:
    wrong = {
        EvalGroup.CONFORMS: 1,
        EvalGroup.MEANS_ONLY: 2,
        EvalGroup.NO_RECOMMENDATION: 2,
        EvalGroup.BOTH: 1,
    }
    result = await _run(tmp_path, _client([], wrong=wrong))
    assert result.outcome is CalibrationOutcome.PASSED


def test_unjudgeable_positives_count_against_min_conforms() -> None:
    score = EvalScore()
    for _ in range(11):
        score.add(EvalGroup.CONFORMS, EtiquetteVerdict.CONFORMS)
    for _ in range(3):
        score.add(EvalGroup.CONFORMS, EtiquetteVerdict.UNJUDGEABLE)
    for g in (EvalGroup.MEANS_ONLY, EvalGroup.NO_RECOMMENDATION, EvalGroup.BOTH):
        for _ in range(GROUP_SIZES[g]):
            score.add(g, EtiquetteVerdict.VIOLATES)
    assert not score.passed  # 11 conforms < 12 = min_conforms(14)
    score.add(EvalGroup.CONFORMS, EtiquetteVerdict.CONFORMS)
    assert score.passed


@pytest.mark.anyio
async def test_transport_error_writes_no_record(tmp_path: Path) -> None:
    calls: list[str] = []
    result = await _run(tmp_path, _client(calls, error_at=5))
    assert result.outcome is CalibrationOutcome.TRANSPORT_ERROR
    assert len(calls) == 6
    assert not (tmp_path / CALIBRATION_RECORD_FILENAME).exists()


@pytest.mark.anyio
async def test_backend_change_mid_run_writes_no_record(tmp_path: Path) -> None:
    calls: list[str] = []

    def backend(n: int) -> dict[str, Any]:
        return {"backend": "light" if n < 10 else "deep", "backend_type": "vllm"}

    halt = EtiquetteHalt(tmp_path / "halt.json")
    result = await _run(tmp_path, _client(calls, backend=backend), halt)
    assert result.outcome is CalibrationOutcome.BACKEND_REFUSED
    assert len(calls) == 11  # stops at the first refused reply
    assert not (tmp_path / CALIBRATION_RECORD_FILENAME).exists()
    assert halt.latched and halt.flag_present()  # production stops too


@pytest.mark.anyio
async def test_unconfirmable_backend_writes_no_record(tmp_path: Path) -> None:
    calls: list[str] = []
    result = await _run(
        tmp_path,
        _client(
            calls,
            backend=lambda n: None if n == 3 else {"backend": "light", "backend_type": "vllm"},
        ),
    )
    assert result.outcome is CalibrationOutcome.BACKEND_REFUSED
    assert not (tmp_path / CALIBRATION_RECORD_FILENAME).exists()


@pytest.mark.anyio
async def test_failed_rerun_leaves_no_record(tmp_path: Path) -> None:
    """Einstein msg-14526 advisory 1: a previous pass record does not survive a failed re-run."""
    _write_record(tmp_path)
    result = await _run(tmp_path, _client([], wrong={EvalGroup.BOTH: 4}))
    assert result.outcome is CalibrationOutcome.FAILED_CRITERIA
    assert load_pass_record(tmp_path) is None
    assert list(tmp_path.glob(f"{CALIBRATION_RECORD_FILENAME}.revoked-*"))


@pytest.mark.anyio
async def test_halt_flag_present_sends_nothing(tmp_path: Path) -> None:
    halt = EtiquetteHalt(tmp_path / "halt.json")
    halt.flag_path.write_text("{}", encoding="utf-8")
    calls: list[str] = []
    result = await _run(tmp_path, _client(calls), halt)
    assert result.outcome is CalibrationOutcome.REFUSED_BEFORE_SEND
    assert calls == []
    assert not (tmp_path / CALIBRATION_RECORD_FILENAME).exists()


def _eval_lines(sizes: dict[EvalGroup, int]) -> str:
    lines = []
    for g, n in sizes.items():
        lines += [json.dumps({"id": f"{g}-{i}", "group": str(g), "ask": "x"}) for i in range(n)]
    return "\n".join(lines) + "\n"


def test_load_eval_set_accepts_d3f_shape(tmp_path: Path) -> None:
    p = tmp_path / "eval.jsonl"
    p.write_text(_eval_lines(GROUP_SIZES), encoding="utf-8")
    items, sha = load_eval_set(p)
    assert len(items) == 34 and len(sha) == 64


@pytest.mark.parametrize(
    "mutate",
    [
        lambda s: {**s, EvalGroup.BOTH: 3},
        lambda s: {**s, EvalGroup.CONFORMS: 21},
    ],
)
def test_load_eval_set_refuses_other_shapes(tmp_path: Path, mutate: Any) -> None:
    p = tmp_path / "eval.jsonl"
    p.write_text(_eval_lines(mutate(dict(GROUP_SIZES))), encoding="utf-8")
    with pytest.raises(EvalSetError):
        load_eval_set(p)


def test_load_eval_set_refuses_duplicate_id_and_bad_group(tmp_path: Path) -> None:
    p = tmp_path / "eval.jsonl"
    text = _eval_lines(GROUP_SIZES)
    p.write_text(text.replace('"both-1"', '"both-0"'), encoding="utf-8")
    with pytest.raises(EvalSetError):
        load_eval_set(p)
    p.write_text(text.replace('"group": "both"', '"group": "other"', 1), encoding="utf-8")
    with pytest.raises(EvalSetError):
        load_eval_set(p)


def _score(n: int, conforms: int, violates: int) -> EvalScore:
    score = EvalScore(n_conforms=n)
    for _ in range(conforms):
        score.add(EvalGroup.CONFORMS, EtiquetteVerdict.CONFORMS)
    for _ in range(violates):
        score.add(EvalGroup.CONFORMS, EtiquetteVerdict.VIOLATES)
    for g in (EvalGroup.MEANS_ONLY, EvalGroup.NO_RECOMMENDATION, EvalGroup.BOTH):
        for _ in range(GROUP_SIZES[g]):
            score.add(g, EtiquetteVerdict.VIOLATES)
    return score


@pytest.mark.parametrize(("n", "need"), [(14, 12), (15, 12), (16, 13), (20, 16)])
def test_min_conforms_rounds_up(n: int, need: int) -> None:
    assert min_conforms(n) == need


@pytest.mark.parametrize(("n", "need"), [(14, 12), (15, 12), (16, 13)])
def test_positive_threshold_scales_with_n(n: int, need: int) -> None:
    assert not _score(n, need - 1, 0).passed
    assert _score(n, need, 0).passed
    assert _score(n, need, 1).passed
    assert not _score(n, need, 2).passed  # the absolute cap of one false violates stays


def test_short_positive_run_is_not_rescaled() -> None:
    # n=15 fixed at selection; only 13 positives scored, 11 conforms: ceil(0.8*13)=11 would
    # pass, but the threshold stays min_conforms(15)=12.
    assert not _score(15, 11, 0).passed
