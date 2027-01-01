"""Tests for ``scripts/attach_trial.py`` (PR-3 prime offline harness, msg-13977 v2)."""

from __future__ import annotations

import importlib.util
import json
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

from spirrow_mindwire.naysayer.principles import build_preamble
from spirrow_mindwire.naysayer.repo_read_verify import build_repo_read_preamble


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
        "messages": [
            {"role": "system", "content": f"{build_preamble()}\n\ntask"},
            {"role": "user", "content": "diff"},
        ],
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
    assert trial.main(["--results", str(res), "build", str(case)]) == 2
    assert json.loads(expected.read_text(encoding="utf-8")) == {"defect": "kept"}


def _done(verdict: str = "VERDICT: APPROVE") -> dict[str, str]:
    # PR review protocol order: body, objections block, final verdict line.
    return {
        "content": f"review\n{trial.COMPLETION_MARKER}\n[]\n{verdict}",
        "finish_reason": "stop",
    }


def test_score_and_summarize_pair_only_both_finished(case: Path, tmp_path: Path) -> None:
    res = tmp_path / "out"
    trial.main(["--results", str(res), "build", str(case)])
    d = res / "c1"
    (d / "today.reply.json").write_text(json.dumps(_done()), encoding="utf-8")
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
    assert summary["paired_comparison"]["wrong_blockings"] == {
        "cases": [],
        "today": 0,
        "attached": 0,
    }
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


def _built(case: Path, tmp_path: Path) -> tuple[Path, Path]:
    res = tmp_path / "out"
    assert trial.main(["--results", str(res), "build", str(case)]) == 0
    return res, res / "c1"


def test_paired_metrics_need_judgements_on_both_sides(case: Path, tmp_path: Path) -> None:
    res, d = _built(case, tmp_path)
    for mode in trial.MODES:
        (d / f"{mode}.reply.json").write_text(json.dumps(_done()), encoding="utf-8")
    (d / "today.judgement.json").write_text(
        '{"wrong_blockings": 2, "unverified": 1, "late_defect": "blocking"}', encoding="utf-8"
    )
    (d / "attached.judgement.json").write_text('{"wrong_blockings": 0}', encoding="utf-8")
    trial.main(["--results", str(res), "score", "c1"])
    trial.main(["--results", str(res), "summarize"])
    summary = json.loads((res / "summary.json").read_text(encoding="utf-8"))
    assert summary["both_finished_cases"] == ["c1"]
    paired = summary["paired_comparison"]
    assert paired["wrong_blockings"] == {"cases": ["c1"], "today": 2, "attached": 0}
    # attached has no unverified / late_defect judgement: pending, never counted as zero.
    assert paired["unverified"] == {"cases": [], "today": 0, "attached": 0}
    assert summary["pending_judgement"]["unverified"] == ["c1"]
    assert summary["pending_judgement"]["late_defect"] == ["c1"]


@pytest.mark.parametrize(
    "reply",
    [
        {"content": "", "finish_reason": "stop"},
        {"content": f"half {trial.COMPLETION_MARKER}", "finish_reason": "length"},
        {"content": "VERDICT: APPROVE", "finish_reason": "stop"},
    ],
)
def test_empty_or_truncated_reply_is_incomplete(reply: dict[str, str]) -> None:
    assert trial.score_reply(reply)["status"] == "incomplete"


def test_send_calls_once_and_refuses_a_second_call(
    case: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, d = _built(case, tmp_path)
    calls: list[int] = []

    async def fake(prompt: object, model: str, max_tokens: int) -> dict[str, object]:
        calls.append(1)
        return {
            "content": "x",
            "seconds": 1.0,
            "usage": {"t": 1},
            "model": model,
            "finish_reason": "stop",
        }

    monkeypatch.setattr(trial, "_send", fake)
    argv = ["--results", str(res), "send", "c1", "today"]
    assert trial.main(argv) == 0
    reply = json.loads((d / "today.reply.json").read_text(encoding="utf-8"))
    assert reply["usage"] == {"t": 1} and reply["finish_reason"] == "stop"
    assert trial.main(argv) == 3
    assert calls == [1]


def test_failed_send_is_recorded_and_not_retried(
    case: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res, d = _built(case, tmp_path)

    async def boom(prompt: object, model: str, max_tokens: int) -> dict[str, object]:
        raise RuntimeError("net")

    monkeypatch.setattr(trial, "_send", boom)
    argv = ["--results", str(res), "send", "c1", "attached"]
    with pytest.raises(RuntimeError):
        trial.main(argv)
    assert (
        json.loads((d / "attached.attempt.json").read_text(encoding="utf-8"))["state"] == "failed"
    )
    assert trial.main(argv) == 3
    assert trial.main(["--results", str(res), "score", "c1"]) == 0
    score = json.loads((d / "score.json").read_text(encoding="utf-8"))
    assert score["attached"] == {"status": "send_failed", "error": "RuntimeError"}
    assert score["today"] == {"status": "not_sent"}
    summary = trial.summarize({"c1": score})
    assert summary["status_by_mode"]["attached"] == {"send_failed": 1}


def test_reserved_attempt_without_reply_is_indeterminate(case: Path, tmp_path: Path) -> None:
    res, d = _built(case, tmp_path)
    (d / "today.attempt.json").write_text(json.dumps({"state": "reserved"}), encoding="utf-8")
    assert trial.main(["--results", str(res), "score", "c1"]) == 0
    score = json.loads((d / "score.json").read_text(encoding="utf-8"))
    assert score["today"] == {"status": "send_indeterminate"}


M = "<!-- mindwire:objections v1 -->"


@pytest.mark.parametrize(
    "content",
    [
        M,
        f"r\n{M}\n[{{bad\nVERDICT: APPROVE",
        f"r\n{M}\n[]",
        f"r\n{M}\n[]\nVERDICT: APPROVE\ntrailing prose",
        f"VERDICT: APPROVE\n{M}\n[]",
        f"r\n{M}\n```json\n[]\nVERDICT: APPROVE",
        # Obj-3-1: the verdict must be its own, single, column-zero line right after the array.
        f"r\n{M}\n[]VERDICT: APPROVE",
        f"r\n{M}\n[]\n    VERDICT: APPROVE",
        f"r\n{M}\n[]\narbitrary intervening prose\nVERDICT: APPROVE",
        f"r\n{M}\n[]\nVERDICT: REQUEST_CHANGES\nVERDICT: APPROVE",
        f"r\n{M}\n```json\n[]```\nVERDICT: APPROVE",
        # Obj-4-1: conflicting verdicts on opposite sides of the marker.
        f"review\nVERDICT: REQUEST_CHANGES\n{M}\n[]\nVERDICT: APPROVE",
    ],
)
def test_marker_without_terminal_format_is_incomplete(content: str) -> None:
    assert trial.score_reply({"content": content, "finish_reason": "stop"})["status"] == (
        "incomplete"
    )


@pytest.mark.parametrize(
    "content",
    [
        # Obj-3-2: a design review may end only in control lines after the array.
        f"review\n{M}\n[]this is malformed",
        f'review\n{M}\n[]\n[{{"class":',
        f"review\n{M}\n[]\nsome prose\nTIER-C-CHECK: none",
        f"review\n{M}\n[]\n  TIER-C-CHECK: none",
        f"review\n{M}\n[]\nTIER-C-CHECK:",
    ],
)
def test_design_review_with_malformed_suffix_is_incomplete(content: str) -> None:
    reply = {"content": content, "finish_reason": "stop"}
    assert trial.score_reply(reply, "design_review")["status"] == "incomplete"


@pytest.mark.parametrize(
    ("content", "kind"),
    [
        (f"r\n{M}\n[]\nVERDICT: REQUEST_CHANGES", "pr_gate"),
        (f"r\n{M}\n```json\n[]\n```\nVERDICT: APPROVE", "pr_gate"),
        (f"r\n{M}\n[]\nTIER-C-CHECK: none", "design_review"),
        (f"r\n{M}\n[]", "design_review"),
        (f"r\n{M}\n[]\n\nTIER-C-CHECK: none\nNEXT: Bohr\n", "design_review"),
        (f"r\n{M}\n[]\n\nVERDICT: APPROVE\n", "pr_gate"),
    ],
)
def test_terminal_format_is_finished(content: str, kind: str) -> None:
    reply = {"content": content, "finish_reason": "stop"}
    assert trial.score_reply(reply, kind)["status"] == "finished"


D = "<details><summary>objections</summary>"


@pytest.mark.parametrize(
    "content",
    [
        # The form msg-11030 was posted in: fenced array inside a details block.
        f"r\n{D}\n\n{M}\n```json\n[]\n```\n\n</details>\n\nNEXT: Bohr",
        f"r\n{D}\n{M}\n```json\n[]\n```\n</details>\nTIER-C-CHECK: none\nNEXT: Bohr\n",
        f"r\n{D}\n{M}\n```\n[]\n```\n</details>",
        # A closed inner block inside the outer block that is still open at the marker.
        f"r\n{D}\n{D}\nInner\n</details>\n{M}\n```json\n[]\n```\n</details>\nNEXT: Bohr",
    ],
)
def test_design_review_in_details_block_is_finished(content: str) -> None:
    reply = {"content": content, "finish_reason": "stop"}
    assert trial.score_reply(reply, "design_review")["status"] == "finished"


@pytest.mark.parametrize(
    "content",
    [
        # No <details> opened before the marker: a stray closing tag is still a suffix.
        f"r\n{M}\n```json\n[]\n```\n</details>\nNEXT: Bohr",
        # An earlier <details> block already closed before the marker: the tag is still stray.
        f"r\n{D}\nEarlier discussion\n</details>\n{M}\n```json\n[]\n```\n</details>\nNEXT: Bohr",
        # Unfenced array: the closing tag is not accepted.
        f"r\n{D}\n{M}\n[]\n</details>\nNEXT: Bohr",
        # Two closing tags, prose after the tag, an indented or same-line tag.
        f"r\n{D}\n{M}\n```json\n[]\n```\n</details>\n</details>\nNEXT: Bohr",
        f"r\n{D}\n{M}\n```json\n[]\n```\n</details>\nmore prose\nNEXT: Bohr",
        f"r\n{D}\n{M}\n```json\n[]\n```\n  </details>\nNEXT: Bohr",
        f"r\n{D}\n{M}\n```json\n[]\n```\n</details>NEXT: Bohr",
    ],
)
def test_design_review_details_close_is_strict(content: str) -> None:
    reply = {"content": content, "finish_reason": "stop"}
    assert trial.score_reply(reply, "design_review")["status"] == "incomplete"


def test_pr_review_does_not_accept_details_close() -> None:
    content = f"r\n{D}\n{M}\n```json\n[]\n```\n</details>\nVERDICT: APPROVE"
    reply = {"content": content, "finish_reason": "stop"}
    assert trial.score_reply(reply, "pr_gate")["status"] == "incomplete"


def test_build_reserves_case_dir_atomically(
    case: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = tmp_path / "res"
    real_mkdir = Path.mkdir

    def racing_mkdir(self: Path, *a: object, **kw: object) -> None:
        # Another build creates the directory between any check and this build's reservation.
        if self == res / "c1" and not kw.get("exist_ok", False):
            real_mkdir(self, parents=True, exist_ok=True)
        real_mkdir(self, *a, **kw)  # type: ignore[arg-type]

    monkeypatch.setattr(Path, "mkdir", racing_mkdir)
    assert trial.main(["--results", str(res), "build", str(case)]) == 2
    assert not (res / "c1" / "expected.json").exists()


def test_send_refuses_a_not_comparable_mode(
    case: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    res = tmp_path / "out"
    real = trial.at.fit_prompt
    monkeypatch.setattr(trial.at, "fit_prompt", lambda r, g, **kw: real(r, g, **{**kw, "limit": 1}))
    trial.main(["--results", str(res), "build", str(case)])
    assert trial.main(["--results", str(res), "send", "c1", "today"]) == 2


@pytest.mark.parametrize("bad", ["../x", "..", "/abs", "a/b", "a\\b", "C:x", ""])
def test_unsafe_case_ids_are_refused(tmp_path: Path, bad: str) -> None:
    with pytest.raises(SystemExit):
        trial.case_dir(tmp_path, bad)


def test_rules_need_the_plain_preamble(case: Path, tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        trial.with_repo_read_rules([trial.ChatMessage("system", "s")])
    data = json.loads(case.read_text(encoding="utf-8"))
    data["messages"][0]["content"] = "s"
    case.write_text(json.dumps(data), encoding="utf-8")
    assert trial.main(["--results", str(tmp_path / "out"), "build", str(case)]) == 2


def test_attached_carries_the_rules_and_today_does_not(case: Path, tmp_path: Path) -> None:
    res = tmp_path / "out"
    assert trial.main(["--results", str(res), "build", str(case)]) == 0
    rules, _version = trial.load_repo_read_rules()
    today = json.loads((res / "c1" / "today.prompt.json").read_text(encoding="utf-8"))
    attached = json.loads((res / "c1" / "attached.prompt.json").read_text(encoding="utf-8"))
    assert rules in attached[0]["content"] and rules not in today[0]["content"]
    assert attached[0]["content"].index(build_preamble()) < attached[0]["content"].index(rules)
    measure = json.loads((res / "c1" / "measure.json").read_text(encoding="utf-8"))
    assert measure["rules"]["in_attached"] is True and measure["rules"]["in_today"] is False
    assert measure["callers"]["symbols"] == ["f()"]
    assert measure["callers"]["spans_selected"] >= 1
    assert measure["callers"]["spans_surviving"] == measure["callers"]["spans_selected"]
    base = [[m["role"], m["content"]] for m in json.loads(case.read_text("utf-8"))["messages"]]
    assert measure["baseline"]["today_prompt_sha256"] == trial._sha256(json.dumps(base))


def test_an_already_ruled_baseline_is_refused(case: Path, tmp_path: Path) -> None:
    # PR #779 gate objection 1: the repo-read preamble contains the plain one, so a baseline
    # that already carries the rules must be refused rather than ruled twice.
    ruled = f"{build_repo_read_preamble()}\n\ntask"
    with pytest.raises(ValueError):
        trial.with_repo_read_rules([trial.ChatMessage("system", ruled)])
    data = json.loads(case.read_text(encoding="utf-8"))
    data["messages"][0]["content"] = ruled
    case.write_text(json.dumps(data), encoding="utf-8")
    assert trial.main(["--results", str(tmp_path / "out"), "build", str(case)]) == 2
    assert not (tmp_path / "out" / "c1" / "today.prompt.json").exists()


def test_harness_commit_is_the_scripts_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PR #779 gate objection 2: run from an unrelated checkout, the recorded commit is still
    # the harness checkout's HEAD.
    other = tmp_path / "other"
    other.mkdir()
    _git(other, "init", "-q")
    (other / "x").write_text("x", encoding="utf-8")
    _git(other, "add", ".")
    _git(other, "commit", "-qm", "x")
    here = Path(__file__).resolve().parents[1] / "scripts"
    expected = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=here, capture_output=True, text=True, check=True
    ).stdout.strip()
    other_head = _git(other, "rev-parse", "HEAD")
    monkeypatch.chdir(other)
    got = trial._harness_commit()
    assert got == expected and got != other_head
    # PR #779 gate round 2 objection 1: an inherited GIT_DIR (and work tree) naming the other
    # checkout is not honoured either.
    monkeypatch.setenv("GIT_DIR", str(other / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(other))
    monkeypatch.setenv("GIT_COMMON_DIR", str(other / ".git"))
    got = trial._harness_commit()
    assert got == expected and got != other_head


def _caller_case(case: Path) -> Path:
    # Two files whose f() calls sit far apart, so each caller span is a separate long span.
    data = json.loads(case.read_text(encoding="utf-8"))
    r = Path(data["git_dir"]).parent
    pad = "".join(f"# padding line {i:03d} {'x' * 60}\n" for i in range(30))
    (r / "b.py").write_text(f"{pad}f()\n{pad}", encoding="utf-8")
    (r / "c.py").write_text(f"{pad}f()\n{pad}", encoding="utf-8")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "callers")
    data["sha"] = _git(r, "rev-parse", "HEAD")
    case.write_text(json.dumps(data), encoding="utf-8")
    return case


def test_caller_counts_after_fitting_drops_callers(
    case: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PR #779 gate objection 3: the surviving count is measured after fitting, not copied
    # from the selected count.
    _caller_case(case)
    full = tmp_path / "full"
    assert trial.main(["--results", str(full), "build", str(case)]) == 0
    m_full = json.loads((full / "c1" / "measure.json").read_text(encoding="utf-8"))
    # f() is hit at a.py L1 and L4, b.py L31 and c.py L31: four caller spans, all fit.
    assert m_full["callers"]["spans_selected"] == 4
    assert m_full["callers"]["spans_surviving"] == 4
    assert m_full["callers"]["grep_capped"] == []
    # One character under the full prompt: fitting drops the last-added caller span (CALLER is
    # the lowest kept priority here), and a long caller span frees far more than one character.
    limit = m_full["attached"]["chars"] - 1
    real = trial.at.fit_prompt
    monkeypatch.setattr(
        trial.at, "fit_prompt", lambda r, g, **kw: real(r, g, **{**kw, "limit": limit})
    )
    short = tmp_path / "short"
    assert trial.main(["--results", str(short), "build", str(case)]) == 0
    m = json.loads((short / "c1" / "measure.json").read_text(encoding="utf-8"))
    assert m["callers"]["spans_selected"] == 4
    assert m["callers"]["spans_surviving"] == 3
    assert m["callers"]["grep_capped"] == []
    assert m["attached"]["not_attached"] == {"over_limit": 1}


def test_capped_caller_search_records_its_note(
    case: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # PR #779 gate objection 3, separated from the fitting test (round 2 advisory): a capped
    # search that still returns spans records the cap note; no fitting limit is changed.
    _caller_case(case)
    monkeypatch.setattr(trial.at, "GREP_MAX_HITS", 2)
    out = tmp_path / "capped"
    assert trial.main(["--results", str(out), "build", str(case)]) == 0
    m = json.loads((out / "c1" / "measure.json").read_text(encoding="utf-8"))
    assert m["callers"]["grep_capped"] == ["grep 'f()': 4 hits, only the first 2 were considered"]
    assert m["callers"]["spans_selected"] >= 1
    assert m["callers"]["spans_surviving"] == m["callers"]["spans_selected"]
    assert m["attached"]["not_attached"] == {}
