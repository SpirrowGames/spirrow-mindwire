"""PR 1c item 5: LATE rate per eligible review, before versus after (msg-15797 Obj-26-4)."""

from __future__ import annotations

import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

ACT = datetime(2027, 1, 10, tzinfo=UTC)


def _load() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "attach_late_rate.py"
    spec = importlib.util.spec_from_file_location("attach_late_rate", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def lr() -> ModuleType:
    return _load()


def _v(pr: int, days: float, msg: int, *, enabled: bool, attached: bool = False) -> dict[str, Any]:
    return {
        "repo": "o/r",
        "pr": pr,
        "head": f"h{pr}",
        "at": (ACT + timedelta(days=days)).isoformat(),
        "comment_id": f"msg-{msg}",
        "attach_enabled": enabled,
        "attached": attached,
    }


def _late(pr: int, n: int = 1) -> dict[str, Any]:
    return {"repo": "o/r", "pr": pr, "head": f"h{pr}", "late": n}


def test_zero_denominators_are_indeterminate(lr: ModuleType) -> None:
    r = lr.compare([], [], ACT)
    assert r["decision"] == "indeterminate"
    assert r["before"]["rate"] is None and r["after"]["rate"] is None
    r = lr.compare([_v(1, -1, 10, enabled=False)], [], ACT)
    assert r["decision"] == "indeterminate"
    assert r["attached_only"]["rate"] == "indeterminate"


def test_two_rates_disagree_overall_governs(lr: ModuleType) -> None:
    # before: 1 LATE in 4 (25%); after: 1 LATE in 5 (20%) overall, but 1 in 1 attached-only.
    before = [_v(i, -1, 10 + i, enabled=False) for i in range(4)]
    after = [_v(10, 1, 100, enabled=True, attached=True)] + [
        _v(11 + i, 1, 101 + i, enabled=True) for i in range(4)
    ]
    r = lr.compare(before + after, [_late(0), _late(10)], ACT)
    assert r["before"]["rate"] == 0.25 and r["after"]["rate"] == 0.2
    assert r["attached_only"]["rate"] == 1.0
    assert r["decision"] == "continue"


def test_higher_after_rate_stops(lr: ModuleType) -> None:
    rows = [_v(1, -1, 10, enabled=False), _v(2, -1, 11, enabled=False), _v(3, 1, 20, enabled=True)]
    assert lr.compare(rows, [_late(3)], ACT)["decision"] == "stop"


def test_rerun_counts_once_as_last_verdict(lr: ModuleType) -> None:
    rows = [_v(1, -1, 10, enabled=False), _v(1, 1, 20, enabled=True, attached=True)]
    r = lr.compare([*rows, _v(2, -2, 5, enabled=False)], [_late(1)], ACT)
    assert r["after"] == {"reviews": 1, "late": 1, "rate": 1.0}
    assert r["before"]["reviews"] == 1


def test_driver_value_decides_period(lr: ModuleType) -> None:
    r = lr.compare([_v(1, 1, 10, enabled=False)], [], ACT)
    assert r["before"]["reviews"] == 1 and r["after"]["reviews"] == 0


def test_unjoined_late_is_reported(lr: ModuleType) -> None:
    r = lr.compare([_v(1, 1, 10, enabled=True)], [_late(9)], ACT)
    assert r["unjoined_late_lines"] == 1 and r["after"]["late"] == 0


def test_cli_prints_one_report(
    lr: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rev = tmp_path / "r.jsonl"
    rev.write_text(json.dumps(_v(1, 1, 10, enabled=True)) + "\n", encoding="utf-8")
    late = tmp_path / "l.jsonl"
    late.write_text("", encoding="utf-8")
    assert (
        lr.main(["--reviews", str(rev), "--late", str(late), "--activation", ACT.isoformat()]) == 0
    )
    assert json.loads(capsys.readouterr().out)["after"]["reviews"] == 1


def test_missing_or_malformed_input_is_refused(
    lr: ModuleType, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # round 1 Obj-1-2
    rev = tmp_path / "r.jsonl"
    rev.write_text(
        json.dumps(_v(1, -1, 10, enabled=False))
        + "\n"
        + json.dumps(_v(2, 1, 11, enabled=True))
        + "\n",
        encoding="utf-8",
    )
    act = ACT.isoformat()
    assert (
        lr.main(["--reviews", str(rev), "--late", str(tmp_path / "nope"), "--activation", act]) == 2
    )
    bad = tmp_path / "bad.jsonl"
    bad.write_text(json.dumps(_late(1)) + "\n" + '{"repo": "o/r", "pr"', encoding="utf-8")
    assert lr.main(["--reviews", str(rev), "--late", str(bad), "--activation", act]) == 2
    empty = tmp_path / "e.jsonl"
    empty.write_text("", encoding="utf-8")
    assert (
        lr.main(
            [
                "--reviews",
                str(rev),
                "--reviews",
                str(tmp_path / "gone"),
                "--late",
                str(empty),
                "--activation",
                act,
            ]
        )
        == 2
    )
    capsys.readouterr()
    assert lr.main(["--reviews", str(rev), "--late", str(empty), "--activation", act]) == 0
    assert json.loads(capsys.readouterr().out)["decision"] == "continue"


@pytest.mark.parametrize("value", [None, -1, 0.9, True, "1"])
def test_invalid_late_count_is_refused(lr: ModuleType, value: object) -> None:
    # round 1 Obj-1-3
    reviews = [_v(1, -1, 10, enabled=False), _v(2, 1, 11, enabled=True)]
    line: dict[str, Any] = {"repo": "o/r", "pr": 2, "head": "h2"}
    if value is not None:
        line["late"] = value
    with pytest.raises(lr.InputError):
        lr.compare(reviews, [line], ACT)


@pytest.mark.parametrize(
    "field, value",
    [
        ("at", "invalid"),
        ("at", None),
        ("attach_enabled", None),
        ("attach_enabled", "true"),
        ("attached", 1),
        ("pr", "2"),
        ("comment_id", None),
    ],
)
def test_unclassifiable_verdict_is_refused(lr: ModuleType, field: str, value: object) -> None:
    # round 2 Obj-2-1: with at="invalid" this verdict used to land in the before period
    bad = _v(3, 2, 12, enabled=True)
    if value is None:
        del bad[field]
    else:
        bad[field] = value
    reviews = [_v(1, -1, 10, enabled=False), _v(2, 1, 11, enabled=True), bad]
    with pytest.raises(lr.InputError):
        lr.compare(reviews, [_late(3)], ACT)
    good = [_v(1, -1, 10, enabled=False), _v(2, 1, 11, enabled=True), _v(3, 2, 12, enabled=True)]
    assert lr.compare(good, [_late(3)], ACT)["decision"] == "stop"


@pytest.mark.parametrize("value", [None, -1, 0.9, True])
def test_malformed_unjoined_late_line_is_refused(lr: ModuleType, value: object) -> None:
    # round 2 Obj-2-2: validation runs before the join
    reviews = [_v(1, -1, 10, enabled=False), _v(2, 1, 11, enabled=True)]
    line: dict[str, Any] = {"repo": "o/r", "pr": 999, "head": "missing"}
    if value is not None:
        line["late"] = value
    with pytest.raises(lr.InputError):
        lr.compare(reviews, [line], ACT)
    ok = lr.compare(reviews, [{"repo": "o/r", "pr": 999, "head": "missing", "late": 1}], ACT)
    assert ok["unjoined_late_lines"] == 1
