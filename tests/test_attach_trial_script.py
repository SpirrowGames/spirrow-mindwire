"""Tests for ``scripts/attach_trial.py`` (PR-3 prime offline harness, msg-13977 v2)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType

import pytest


def _load() -> ModuleType:
    path = Path(__file__).resolve().parents[1] / "scripts" / "attach_trial.py"
    spec = importlib.util.spec_from_file_location("attach_trial", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


trial = _load()


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        check=True,
    )
    return out.stdout.decode().strip()


@pytest.fixture
def case(tmp_path: Path) -> Path:
    r = tmp_path / "r"
    r.mkdir()
    _git(r, "init", "-q")
    _git(r, "config", "core.autocrlf", "false")
    (r / "a.py").write_bytes(b"def f():\n    return 1\n\nf()\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "init")
    data = {
        "case_id": "c1",
        "kind": "pr_gate",
        "git_dir": str(r / ".git"),
        "sha": _git(r, "rev-parse", "HEAD"),
        "messages": [{"role": "system", "content": "s"}, {"role": "user", "content": "diff"}],
        "spans": [{"path": "a.py", "start": 1, "end": 2, "priority": "CHANGED_UNIT"}],
        "symbols": ["f()"],
        "expected": {"defect": "d", "path": "a.py", "line": 2},
    }
    p = tmp_path / "case.json"
    p.write_text(json.dumps(data), encoding="utf-8")
    return p


def test_build_writes_both_prompts_and_expected_first(case: Path, tmp_path: Path) -> None:
    res = tmp_path / "out"
    assert trial.main(["--results", str(res), "build", str(case)]) == 0
    measure = json.loads((res / "c1" / "measure.json").read_text(encoding="utf-8"))
    assert measure["today"]["comparable"] and measure["attached"]["comparable"]
    assert measure["attached"]["chars"] > measure["today"]["chars"]
    attached = json.loads((res / "c1" / "attached.prompt.json").read_text(encoding="utf-8"))
    assert "a.py L1-L2" in attached[-1]["content"]
    expected = res / "c1" / "expected.json"
    expected.write_text('{"defect": "kept"}', encoding="utf-8")
    trial.main(["--results", str(res), "build", str(case)])
    assert json.loads(expected.read_text(encoding="utf-8")) == {"defect": "kept"}


def test_score_and_summarize_pair_only_both_finished(case: Path, tmp_path: Path) -> None:
    res = tmp_path / "out"
    trial.main(["--results", str(res), "build", str(case)])
    d = res / "c1"
    (d / "today.reply.json").write_text(json.dumps({"content": "verdict"}), encoding="utf-8")
    (d / "attached.reply.json").write_text(
        json.dumps(
            {
                "content": (
                    '<!-- mindwire:read-request v1 -->\n[{"op":"list","source":"head","path":""}]'
                )
            }
        ),
        encoding="utf-8",
    )
    (d / "today.judgement.json").write_text('{"wrong_blockings": 1}', encoding="utf-8")
    assert trial.main(["--results", str(res), "score", "c1"]) == 0
    score = json.loads((d / "score.json").read_text(encoding="utf-8"))
    assert score["today"]["status"] == "finished"
    assert score["attached"]["status"] == "not_finished"
    assert score["attached"]["requests_by_kind"] == {"list": 1}
    trial.main(["--results", str(res), "summarize"])
    summary = json.loads((res / "summary.json").read_text(encoding="utf-8"))
    assert summary["both_finished_cases"] == []
    assert summary["paired_comparison"]["today"]["wrong_blockings"] == 0
    assert summary["not_finished_cases"]["attached"] == ["c1"]


def test_not_comparable_mode_gets_no_prompt(
    case: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = tmp_path / "out"
    real = trial.at.fit_prompt
    monkeypatch.setattr(trial.at, "fit_prompt", lambda r, g, **kw: real(r, g, **{**kw, "limit": 1}))
    trial.main(["--results", str(res), "build", str(case)])
    measure = json.loads((res / "c1" / "measure.json").read_text(encoding="utf-8"))
    assert not measure["today"]["comparable"] and not measure["attached"]["comparable"]
    assert not (res / "c1" / "today.prompt.json").exists()
