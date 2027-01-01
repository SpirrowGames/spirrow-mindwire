"""T-decider-tierc-replay-eval: fixture builder, replay billing brake / resume, report maths.

Pins the conditions msg-4224 / msg-4226 attached to the design (Einstein approval msg-4227):

* seal (a) — nothing after the escalation reaches the state;
* seal (b) — roster = authors up to the escalation, ``roster_source`` recorded;
* seal (c) — ``now`` is mandatory in the builder;
* the builder's gate result is exactly the live ``compute_gate_result`` (retry_lookup=never);
* neither new script imports ``spirrow_mindwire.decision_request`` and both run with the
  dashboard env var unset (ADR-2026-09-18-22 fail-fast stays out of the path);
* ``--max-calls`` stops before exceeding the cap; ``--resume`` skips keys already decided.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.conductor.handoff import HandoffKind, resolve_handoff
from spirrow_mindwire.decider.hook import compute_gate_result, never_retry
from spirrow_mindwire.decider.questions import TIERC_QUESTIONS_V1
from spirrow_mindwire.decider.result import DecisionOutcome, DecisionResult
from spirrow_mindwire.decider.state import state_builder
from spirrow_mindwire.decider.verdict import build_out_of_gate_verdict
from spirrow_mindwire.decider.wire import (
    POLICY_REPLAY_TIERC,
    build_decide_request,
    gate_result_to_dict,
)
from spirrow_mindwire.value_objects import Role

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"{name}_module", ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{name}_module"] = mod
    spec.loader.exec_module(mod)
    return mod


builder = _load("build_tierc_eval_fixture")
report = _load("tierc_eval_report")
replay = _load("decider_replay")

T0 = datetime(2026, 9, 10, 12, 0, tzinfo=UTC)


def _msg(i: int, author: str, content: str, role: str | None = None) -> Any:
    return builder.RawMessage(
        msg_id=f"msg-{i}",
        author=author,
        content=content,
        timestamp=T0 + timedelta(minutes=i),
        role=role,
        next_participant=None,
    )


def _thread() -> list[Any]:
    return [
        _msg(1, "Fermi", "goal\n\nNEXT: Bohr"),
        _msg(2, "Bohr", "design\n\nNEXT: Einstein", role="proposer"),
        _msg(3, "Einstein", "ok\n\nNEXT: Bohr", role="naysayer"),
        _msg(4, "Bohr", "please decide\n\nTIER-C: scope\nNEXT: human", role="proposer"),
        _msg(5, "Heisenberg", "FUTURE-ONLY-TEXT\n\nNEXT: Bohr", role="implementer"),
        _msg(6, "Latecomer", "FUTURE-ONLY-TEXT-2\n\nNEXT: human", role="proposer"),
    ]


def _row(current: dict[str, Role] | None = None) -> dict[str, Any]:
    msgs = _thread()
    return dict(
        builder.build_eval_row(
            project="spirrow-mindwire",
            thread_id="T-x",
            messages=msgs,
            head_index=3,
            current_roster=current or {},
            now=msgs[3].timestamp,
            set_name="eval",
        )
    )


def test_seal_a_nothing_after_the_escalation_reaches_the_state() -> None:
    row = _row()
    blob = json.dumps(row, ensure_ascii=False)
    assert "FUTURE-ONLY-TEXT" not in blob
    assert "msg-5" not in blob and "msg-6" not in blob
    assert row["recent_events"][0]["msg_id"] == "msg-4"
    assert row["head_summary"].startswith("please decide")
    assert row["round_index"] == 3
    assert row["parsed_next"] == "human"


def test_seal_b_roster_is_authors_so_far_with_source() -> None:
    row = _row()
    assert row["roster"] == {"Bohr": "proposer", "Einstein": "naysayer"}
    assert "Heisenberg" not in row["roster"] and "Latecomer" not in row["roster"]
    assert row["roster_source"] == "historical"
    assert row["live_entry"] is True

    fallback = _row(current={"Fermi": Role.PROPOSER})
    assert fallback["roster"]["Fermi"] == "proposer"
    assert fallback["roster_source"] == "current_fallback"


def test_seal_c_now_is_mandatory() -> None:
    msgs = _thread()
    with pytest.raises(ValueError, match="now is required"):
        builder.build_eval_row(
            project="p",
            thread_id="T-x",
            messages=msgs,
            head_index=3,
            current_roster={},
            now=None,
            set_name="eval",
        )


def test_gate_is_the_live_compute_gate_result() -> None:
    msgs = _thread()
    expected = compute_gate_result(
        body=msgs[3].content, author="Bohr", now=msgs[3].timestamp, retry_lookup=never_retry
    )
    assert _row()["gate_result"] == gate_result_to_dict(expected)


def test_escalation_selection_and_sets() -> None:
    msgs = _thread()
    rows = builder.rows_for_thread(project="p", thread_id="T-x", messages=msgs, current_roster={})
    assert [r["msg_id"] for r, _ in rows] == ["msg-4", "msg-6"]
    assert rows[0][0]["tier_c_label"] == "scope"
    old = builder.RawMessage(
        msg_id="m",
        author="Bohr",
        content="x\nTIER-C: scope\nNEXT: human",
        timestamp=datetime(2026, 8, 1, tzinfo=UTC),
        role=None,
        next_participant=None,
    )
    assert builder.classify_set(old, "scope") == "retro_candidate"
    assert builder.classify_set(old, None) is None
    assert builder.classify_set(msgs[3], None) == "eval"


def _with_field(m: Any, field: str) -> Any:
    return dataclasses.replace(m, next_participant=field)


def test_selection_routes_against_the_conductor_roster_not_an_empty_one() -> None:
    """PR-gate #349: ``resolve_handoff`` depends on the roster, so selection must pass one.

    Against ``{}`` a ``next_participant`` naming a persona is FIELD_UNRESOLVABLE → HUMAN; the
    live conductor (configured roster) routes it to the persona, so it is not an escalation.
    """
    msgs = _thread()
    # msg-3: field names Bohr, known only from his own earlier message (historical overlay).
    msgs[2] = _with_field(_msg(3, "Einstein", "ok, no body token", role="naysayer"), "Bohr")
    # msg-5: field names Einstein, known from the configured roster (no body NEXT either).
    msgs[4] = _with_field(_msg(5, "Heisenberg", "done", role="implementer"), "Einstein")
    roster = {"Einstein": Role.NAYSAYER}
    rows = builder.rows_for_thread(
        project="p", thread_id="T-x", messages=msgs, current_roster=roster
    )
    assert [r["msg_id"] for r, _ in rows] == ["msg-4", "msg-6"]
    # The pre-fix behaviour, pinned so the test proves what it guards against.
    assert resolve_handoff("done", {}, next_participant="Einstein").kind is HandoffKind.HUMAN


def test_selection_keeps_a_sentinel_field_that_diverges_from_a_persona_body() -> None:
    """The flip side: field ``none`` + body ``NEXT: Bohr`` is TARGET_DIVERGENCE → HUMAN once
    Bohr resolves; against ``{}`` the body was ABSENT and the field won silently."""
    msgs = _thread()
    msgs[2] = _with_field(msgs[2], "none")
    roster = {"Bohr": Role.PROPOSER, "Einstein": Role.NAYSAYER}
    rows = builder.rows_for_thread(
        project="p", thread_id="T-x", messages=msgs, current_roster=roster
    )
    assert [r["msg_id"] for r, _ in rows] == ["msg-3", "msg-4", "msg-6"]
    assert rows[0][0]["author_wrote_next_human"] is False
    assert rows[0][0]["live_entry"] is False


def test_outputs_split_and_following_only_in_materials() -> None:
    population, fixture, materials, manifest = builder.build_outputs([("p", "T-x", _thread())], {})
    assert manifest["rows"] == 2
    # msg-4 (Bohr) and msg-6 (Latecomer) are both proposer-authored eval-window rows.
    assert [r["eval_set"] for r in population] == ["body", "body"]
    assert len(fixture) == len(materials) == 2
    # the fixture carries no label and none of the later messages (seal (a) holds per row)
    assert all("label" not in r for r in fixture)
    assert "FUTURE-ONLY-TEXT" not in json.dumps(fixture[0], ensure_ascii=False)
    m0 = materials[0]
    assert [x["msg_id"] for x in m0["following"]] == ["msg-5", "msg-6"]
    assert [x["msg_id"] for x in m0["prior"]] == ["msg-1", "msg-2", "msg-3"]
    assert m0["body"].startswith("please decide") and m0["body_truncated"] is False
    assert "gate_result" not in m0 and "decision" not in m0


def test_eval_set_rules() -> None:
    base = {"set": "eval", "live_entry": True, "gate_result": {"verdict": "bounce"}}
    assert builder.eval_set_of(base) == "body"
    assert builder.eval_set_of({**base, "live_entry": False}) == "gate_only"
    admit = {**base, "live_entry": False, "gate_result": {"verdict": "admit"}}
    assert builder.eval_set_of(admit) == "supplement"
    assert builder.eval_set_of({**base, "set": "retro_candidate"}) == "supplement"


def test_material_body_cap() -> None:
    msgs = _thread()
    long = builder.RawMessage(
        msg_id="msg-9",
        author="Bohr",
        content="x" * 9000 + "\nNEXT: human",
        timestamp=T0,
        role="proposer",
        next_participant=None,
    )
    row = {
        "thread_id": "T",
        "round_index": 0,
        "project": "p",
        "msg_id": "msg-9",
        "author": "Bohr",
        "posted_at": "t",
        "eval_set": "body",
    }
    m = builder.material_row(row, [*msgs[:2], long], 2)
    assert len(m["body"]) == 8000 and m["body_truncated"] is True and m["body_chars"] > 9000


def test_duplicate_key_across_projects_raises() -> None:
    with pytest.raises(ValueError, match="duplicate"):
        builder.build_outputs([("p1", "T-x", _thread()), ("p2", "T-x", _thread())], {})


@pytest.mark.parametrize(
    "script", ["build_tierc_eval_fixture", "tierc_eval_report", "label_eval_set"]
)
def test_scripts_do_not_import_decision_request(script: str) -> None:
    env = {k: v for k, v in os.environ.items() if "DASHBOARD" not in k}
    path = ROOT / "scripts" / f"{script}.py"
    code = (
        "import importlib.util, sys\n"
        f"spec = importlib.util.spec_from_file_location('m', r'{path}')\n"
        "m = importlib.util.module_from_spec(spec); sys.modules['m'] = m\n"
        "spec.loader.exec_module(m)\n"
        "bad = [k for k in sys.modules if k.startswith('spirrow_mindwire.decision_request')]\n"
        "print(bad); sys.exit(1 if bad else 0)\n"
    )
    r = subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True)
    assert r.returncode == 0, r.stdout + r.stderr


# ---------------------------------------------------------------------------
# replay: --max-calls / --resume
# ---------------------------------------------------------------------------


def _answers(g: float, s: float) -> dict[str, float]:
    return {q.key: (g if q.kind.value == "genuine" else s) for q in TIERC_QUESTIONS_V1}


class _FakeClient:
    def __init__(self, *a: Any, **k: Any) -> None:
        pass

    async def __aenter__(self) -> _FakeClient:
        return self

    async def __aexit__(self, *a: Any) -> None:
        return None


def _fake_replay(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    calls: list[int] = []

    async def fake_decide_once(state: Any, *, client: Any, policy: str) -> DecisionResult:
        calls.append(state.round_index)
        a = _answers(0.1, 0.9)
        return DecisionResult(
            outcome=DecisionOutcome.EVALUATED,
            decision_id=f"d{state.round_index}",
            provider="jev",
            raw_answers={k: {"type": "noul", "noul": v} for k, v in a.items()},
            verdict=build_out_of_gate_verdict(a),
            policy=policy,
        )

    monkeypatch.setattr(replay, "decide_once", fake_decide_once)
    monkeypatch.setattr(replay, "LexoraClient", _FakeClient)
    return calls


def _fixture(tmp_path: Path, n: int) -> Path:
    p = tmp_path / "fx.jsonl"
    rows = []
    for i in range(n):
        rows.append(
            {
                "thread_id": "T-x",
                "round_index": i,
                "roster": {"Bohr": "proposer"},
                "head_summary": "h",
                "recent_events": [],
                "parsed_next": "human",
                "prev_next": None,
                "diff_stat": None,
                "gate_result": {
                    "verdict": "bounce",
                    "kind": "BOUNCED",
                    "label": None,
                    "retry_admit_reason": None,
                    "bounce_reason": "no-label",
                },
            }
        )
    p.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
    return p


def test_max_calls_stops_before_exceeding(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _fake_replay(monkeypatch)
    out = tmp_path / "out.jsonl"
    rc = replay.run_tierc_replay(
        fixture=_fixture(tmp_path, 5), out=out, mode="dry-run", endpoint="http://x", max_calls=2
    )
    assert rc == 0
    assert calls == [0, 1]
    assert [
        json.loads(line)["round_index"] for line in out.read_text(encoding="utf-8").splitlines()
    ] == [0, 1]


def test_resume_skips_done_keys(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    calls = _fake_replay(monkeypatch)
    out = tmp_path / "out.jsonl"
    fx = _fixture(tmp_path, 5)
    replay.run_tierc_replay(fixture=fx, out=out, mode="dry-run", endpoint="http://x", max_calls=2)
    calls.clear()
    replay.run_tierc_replay(fixture=fx, out=out, mode="dry-run", endpoint="http://x", resume=True)
    assert calls == [2, 3, 4]
    keys = [
        json.loads(line)["round_index"] for line in out.read_text(encoding="utf-8").splitlines()
    ]
    assert keys == [0, 1, 2, 3, 4]


def test_brake_flags_need_endpoint(tmp_path: Path) -> None:
    fx = _fixture(tmp_path, 1)
    assert replay.run_tierc_replay(fixture=fx, out=None, mode="dry-run", max_calls=1) == 2
    assert (
        replay.run_tierc_replay(
            fixture=fx, out=None, mode="dry-run", endpoint="http://x", resume=True
        )
        == 2
    )


# ---------------------------------------------------------------------------
# report maths
# ---------------------------------------------------------------------------


def _lab(label: str, rationale: str = "r") -> Any:
    return report.Label(label=label, category=None, rationale=rationale)


def test_consensus_disagreement_is_ambiguous() -> None:
    a = {("T", 1): _lab("genuine"), ("T", 2): _lab("spurious"), ("T", 3): _lab("spurious")}
    b = {("T", 1): _lab("genuine"), ("T", 2): _lab("genuine")}
    c = report.consensus({"Bohr": a, "Einstein": b})
    assert c == {("T", 1): "genuine", ("T", 2): "ambiguous", ("T", 3): "ambiguous"}


def test_unknown_label_raises() -> None:
    with pytest.raises(ValueError, match="unknown label"):
        report.load_labels([{"thread_id": "T", "round_index": 1, "label": "genuin"}])


def test_kappa() -> None:
    a = {("T", i): x for i, x in enumerate(["g", "g", "s", "s"])}
    k, n = report.cohen_kappa(a, dict(a))
    assert n == 4 and k == pytest.approx(1.0)
    b = {("T", i): x for i, x in enumerate(["g", "s", "g", "s"])}
    k2, _ = report.cohen_kappa(a, b)
    assert k2 == pytest.approx(0.0)


def _row_obj(i: int, g: float, s: float) -> Any:
    return report.Row(
        key=("T", i),
        msg_id=f"msg-{i}",
        author="Bohr",
        project="p",
        gate_bucket="x",
        grey_zone=False,
        live_entry=True,
        roster_source="historical",
        body_head="b",
        scores=_answers(g, s),
        server_verdict="UNSURE",
        outcome="evaluated",
        latency_ms=10,
        eval_set="body",
    )


def test_headline_and_misses_recompute_from_raw_answers() -> None:
    rows = [_row_obj(1, 0.05, 0.9), _row_obj(2, 0.05, 0.9), _row_obj(3, 0.5, 0.1)]
    labs = {
        "Bohr": {
            ("T", 1): _lab("spurious"),
            ("T", 2): _lab("genuine", "goal change"),
            ("T", 3): _lab("genuine"),
        }
    }
    truth = report.consensus(labs)
    th = report.TierCThresholds()
    h = report.headline(rows, truth, th)
    assert h["reduction (spurious → LIKELY_NOT)"].startswith("1/1")
    assert h["recall genuine (reaches human)"].startswith("1/2")
    m = report.misses(rows, truth, labs, th)
    assert len(m) == 1 and "msg-2" in m[0] and "goal change" in m[0]


def test_auc() -> None:
    assert report.auc([0.9, 0.8], [0.1, 0.2]) == pytest.approx(1.0)
    assert report.auc([0.5], [0.5]) == pytest.approx(0.5)
    assert report.auc([], [0.1]) is None


def test_render_smoke_reports_grey_zone_first() -> None:
    rows = [_row_obj(1, 0.05, 0.9)]
    text = report.render(rows, {"Bohr": {("T", 1): _lab("spurious")}}, report.TierCThresholds())
    head = text.split("## (A) Jev")[0]
    assert "(B) grey zone" in head and "0/1" in head


def test_category_other_counts_as_ambiguous() -> None:
    labs = report.load_labels(
        [{"thread_id": "T", "round_index": 1, "label": "spurious", "category": "OTHER"}]
    )
    assert labs[("T", 1)].label == "ambiguous"


def test_supplement_is_not_in_headline() -> None:
    body = _row_obj(1, 0.05, 0.9)
    sup = report.Row(**{**body.__dict__, "key": ("T", 2), "eval_set": "supplement"})
    labs = {"Bohr": {("T", 1): _lab("spurious"), ("T", 2): _lab("genuine")}}
    text = report.render([body, sup], labs, report.TierCThresholds())
    head = text.split("## Supplement set")[0]
    assert "recall genuine (reaches human): n/a (0)" in head
    assert "179 rows cannot be reproduced" in text


# ---------------------------------------------------------------------------
# corrections (msg-4298 / msg-4300 / msg-4302) — synthetic files only, never the real data
# ---------------------------------------------------------------------------


def _write_lines(path: Path, rows: list[dict[str, Any]]) -> Path:
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
    return path


def _report_inputs(tmp_path: Path) -> tuple[Path, Path, Path]:
    fx = _write_lines(
        tmp_path / "fixture.jsonl",
        [
            {"thread_id": "T", "round_index": i, "msg_id": f"msg-{i}", "eval_set": "body"}
            for i in (1, 2)
        ],
    )
    rp = _write_lines(
        tmp_path / "replay.jsonl",
        [{"thread_id": "T", "round_index": i, "state": {}} for i in (1, 2)],
    )
    lb = _write_lines(
        tmp_path / "labels.jsonl",
        [{"thread_id": "T", "round_index": i, "label": "spurious"} for i in (1, 2)],
    )
    return fx, rp, lb


def _corr(tmp_path: Path, fx: Path, **over: Any) -> Path:
    body: dict[str, Any] = {
        "schema": 1,
        "fixture_sha256": report.file_sha256(fx),
        "selection_code_commit": "abc123",
        "keep": [{"thread_id": "T", "round_index": 1, "msg_id": "msg-1"}],
        "exclude": [
            {"thread_id": "T", "round_index": 2, "msg_id": "msg-2", "reason": "not_an_escalation"}
        ],
    }
    body.update(over)
    path = tmp_path / "corr.json"
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


def _report_main(tmp_path: Path, *extra: str) -> tuple[int, str]:
    fx, rp, lb = _report_inputs(tmp_path)
    out = tmp_path / "report.md"
    args = ["--replay", str(rp), "--fixture", str(fx), "--labels", f"a={lb}", "--out", str(out)]
    rc = report.main([*args, *extra])
    return rc, out.read_text(encoding="utf-8") if out.exists() else ""


def test_report_without_corrections_counts_every_row(tmp_path: Path) -> None:
    rc, text = _report_main(tmp_path)
    assert rc == 0
    assert "corrections: **none applied**" in text
    assert "rows replayed: body 2" in text


def test_report_refuses_the_uncorrected_fixture_without_corrections(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    fx, _, _ = _report_inputs(tmp_path)
    monkeypatch.setattr(report, "UNCORRECTED_FIXTURE_SHA256", report.file_sha256(fx))
    rc, text = _report_main(tmp_path)
    assert rc == 2 and text == ""
    assert report.CORRECTIONS_PATH_2026_09_28 in capsys.readouterr().err
    # ... and the same fixture goes through once corrections are given.
    rc, text = _report_main(tmp_path, "--corrections", str(_corr(tmp_path, fx)))
    assert rc == 0


def test_report_applies_corrections_to_rows_and_labels(tmp_path: Path) -> None:
    fx, _, _ = _report_inputs(tmp_path)
    corr = _corr(tmp_path, fx)
    rc, text = _report_main(tmp_path, "--corrections", str(corr))
    assert rc == 0
    assert "corrections: **applied**" in text and "**1 / 2** replayed" in text
    assert report.file_sha256(corr) in text and "abc123" in text
    assert "rows replayed: body 1" in text


def test_corrections_for_another_fixture_are_refused(tmp_path: Path) -> None:
    fx, _, _ = _report_inputs(tmp_path)
    corr = _corr(tmp_path, fx, fixture_sha256="0" * 64)
    rc, _ = _report_main(tmp_path, "--corrections", str(corr))
    assert rc == 2
    with pytest.raises(report.CorrectionsError, match="written for fixture sha"):
        report.load_corrections(corr, report.read_jsonl(fx), report.file_sha256(fx))


@pytest.mark.parametrize(
    ("over", "match"),
    [
        ({"keep": [{"thread_id": "T", "round_index": 9, "msg_id": "msg-9"}]}, "not in the fixture"),
        ({"keep": [{"thread_id": "T", "round_index": 1, "msg_id": "msg-x"}]}, "has msg_id"),
        ({"keep": []}, "in neither list"),
        (
            {"keep": [{"thread_id": "T", "round_index": 2, "msg_id": "msg-2"}]},
            "kept and excluded",
        ),
        ({"schema": 2}, "schema-1"),
    ],
)
def test_corrections_that_do_not_fit_the_fixture_are_refused(
    tmp_path: Path, over: dict[str, Any], match: str
) -> None:
    fx, _, _ = _report_inputs(tmp_path)
    with pytest.raises(report.CorrectionsError, match=match):
        report.load_corrections(
            _corr(tmp_path, fx, **over), report.read_jsonl(fx), report.file_sha256(fx)
        )


def test_missing_corrections_file_is_a_clear_error(tmp_path: Path) -> None:
    rc, _ = _report_main(tmp_path, "--corrections", str(tmp_path / "nope.json"))
    assert rc == 2


def test_corrections_for_keeps_identical_rows_and_explains_exclusions() -> None:
    """The builder side: an old fixture holding one field-driven handoff (selected by the empty
    roster bug) gets it excluded with the old/new resolution; the real escalation is kept only
    because its rebuilt line is byte-identical; a row the old fixture lacks is ``added``."""
    msgs = _thread()
    msgs[2] = _with_field(_msg(3, "Einstein", "ok, no body token", role="naysayer"), "Bohr")
    roster = {"Einstein": Role.NAYSAYER}

    def old_row(i: int) -> dict[str, Any]:
        row: dict[str, Any] = builder.build_eval_row(
            project="p",
            thread_id="T-x",
            messages=msgs,
            head_index=i,
            current_roster=roster,
            now=msgs[i].timestamp,
            set_name="eval",
        )
        row["eval_set"] = builder.eval_set_of(row)
        return row

    original = "".join(builder._fixture_line(old_row(i)) + "\n" for i in (2, 3))
    out = builder.corrections_for(
        original_fixture_text=original,
        threads=[("p", "T-x", msgs)],
        current_roster=roster,
        selection_code_commit="c0ffee",
    )
    assert [e["msg_id"] for e in out["keep"]] == ["msg-4"]
    (ex,) = out["exclude"]
    assert ex["msg_id"] == "msg-3" and ex["reason"] == "not_an_escalation"
    assert ex["detail"]["empty_roster"] == "human/field_unresolvable"
    assert ex["detail"]["conductor_roster"] == "role/Bohr"
    assert [e["msg_id"] for e in out["added"]] == ["msg-6"]
    assert out["counts"] == {
        "fixture": 2,
        "keep": 1,
        "exclude": {"not_an_escalation": 1},
        "added": 1,
    }
    assert out["fixture_sha256"] == hashlib.sha256(original.encode("utf-8")).hexdigest()


@pytest.mark.parametrize(
    ("threads_of", "detail"),
    [
        (lambda msgs: [], {"thread_found": False, "message_at_index": None}),
        (lambda msgs: [("p", "T-x", msgs[:2])], {"thread_found": True, "message_at_index": None}),
        (
            lambda msgs: [("p", "T-x", [msgs[0], msgs[1], msgs[3], msgs[4]])],
            {"thread_found": True, "message_at_index": "msg-4"},
        ),
    ],
    ids=["thread_gone", "history_truncated", "message_removed"],
)
def test_corrections_for_excludes_rows_whose_source_message_is_gone(
    threads_of: Any, detail: dict[str, Any]
) -> None:
    """PR-gate on #350 @ d97d20a: a row whose thread or message the chatroom no longer holds is
    excluded as ``source_message_missing``, not a KeyError / IndexError."""
    msgs = _thread()
    msgs[2] = _with_field(_msg(3, "Einstein", "ok, no body token", role="naysayer"), "Bohr")
    roster = {"Einstein": Role.NAYSAYER}
    row: dict[str, Any] = builder.build_eval_row(
        project="p",
        thread_id="T-x",
        messages=msgs,
        head_index=2,
        current_roster=roster,
        now=msgs[2].timestamp,
        set_name="eval",
    )
    row["eval_set"] = builder.eval_set_of(row)
    out = builder.corrections_for(
        original_fixture_text=builder._fixture_line(row) + "\n",
        threads=threads_of(msgs),
        current_roster=roster,
        selection_code_commit="c0ffee",
    )
    (ex,) = out["exclude"]
    assert ex["msg_id"] == "msg-3" and ex["reason"] == "source_message_missing"
    assert ex["detail"] == detail
    assert out["keep"] == []


def test_as_of_drops_later_messages_and_empty_threads() -> None:
    msgs = _thread()
    cut = msgs[2].timestamp
    out = builder.as_of([("p", "T-x", msgs), ("p", "T-late", msgs[4:])], cut)
    assert [(t, len(m)) for _, t, m in out] == [("T-x", 3)]


# ---------------------------------------------------------------------------
# labeller (msg-4231 / msg-4233)
# ---------------------------------------------------------------------------

labeller = _load("label_eval_set")


def _materials(n: int) -> list[dict[str, Any]]:
    return [
        {
            "thread_id": "T",
            "round_index": i,
            "project": "p",
            "author": "Bohr",
            "posted_at": "t",
            "eval_set": "body",
            "body": f"body {i}",
            "body_truncated": False,
            "body_chars": 6,
            "prior": [],
            "following": [],
        }
        for i in range(n)
    ]


def _answer(keys: list[tuple[str, int]], label: str = "spurious") -> str:
    lines = [
        json.dumps(
            {"thread_id": t, "round_index": r, "label": label, "category": "IMPL", "rationale": "x"}
        )
        for t, r in keys
    ]
    return "```jsonl\n" + "\n".join(lines) + "\n```"


def _items_sent(messages: list[Any]) -> list[dict[str, Any]]:
    return list(json.loads(messages[1].content.split("\n\n", 1)[1]))


class _FakeLexora:
    def __init__(self, replies: list[Any]) -> None:
        self.replies = list(replies)
        self.sent: list[list[Any]] = []

    async def chat_completion(self, *, model: str, messages: list[Any], max_tokens: int) -> Any:
        from spirrow_mindwire.lexora.client import ChatCompletion

        self.sent.append(messages)
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        if callable(r):
            r = r(messages)
        return ChatCompletion(
            content=r,
            reasoning_content=None,
            finish_reason="stop",
            model="m-" + model,
            usage={"prompt_tokens": 5},
        )

    async def stats_costs_recent(self, *, limit: int = 50) -> list[dict[str, Any]]:
        return [{"model": "m-naysayer", "tokens_input": 5, "backend": "gemini", "cost_usd": 0.1}]


def _echo(messages: list[Any]) -> str:
    return _answer([(i["thread_id"], i["round_index"]) for i in _items_sent(messages)])


async def _nosleep(_: float) -> None:
    return None


def _run(client: Any, tmp_path: Path, n: int, batch: int = 15, who: str = "naysayer-tier") -> Any:
    import asyncio

    return asyncio.run(
        labeller.label_all(
            client=client,
            labeller=who,
            materials=_materials(n),
            system="SYS",
            out_dir=tmp_path,
            batch_size=batch,
            sleep=_nosleep,
        )
    )


def _label_lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines()]


def test_parse_answer_rejects_wrong_keys_and_values() -> None:
    keys = [("T", 0), ("T", 1)]
    assert len(labeller.parse_answer(_answer(keys), keys)) == 2
    with pytest.raises(ValueError, match="keys differ"):
        labeller.parse_answer(_answer(keys[:1]), keys)
    with pytest.raises(ValueError, match="label"):
        labeller.parse_answer(_answer(keys, label="maybe"), keys)
    with pytest.raises(ValueError, match="block"):
        labeller.parse_answer("no block", keys)


def test_labels_written_with_provenance(tmp_path: Path) -> None:
    stats = _run(_FakeLexora([_echo, _echo]), tmp_path, 20)
    rows = _label_lines(tmp_path / "labels.naysayer-tier.jsonl")
    assert len(rows) == 20 and stats["batches"] == 2
    assert rows[0]["backend"] == "gemini" and rows[0]["batch"] == 0 and rows[-1]["batch"] == 1
    assert rows[0]["prompt_sha256"] == labeller.sha256_text("SYS")


def test_format_failure_retries_once_then_stops_and_writes_nothing(tmp_path: Path) -> None:
    fake = _FakeLexora([_echo, "garbage", "garbage again"])
    with pytest.raises(labeller.LabelStopError, match="format failure"):
        _run(fake, tmp_path, 20)
    assert len(_label_lines(tmp_path / "labels.naysayer-tier.jsonl")) == 15  # batch 1 not written
    assert len(list((tmp_path / "failures").iterdir())) == 1
    assert len(fake.sent) == 3


def test_format_failure_then_success_on_retry(tmp_path: Path) -> None:
    _run(_FakeLexora(["garbage", _echo]), tmp_path, 3)
    assert len(_label_lines(tmp_path / "labels.naysayer-tier.jsonl")) == 3


def test_transport_retries_three_times_then_stops(tmp_path: Path) -> None:
    from spirrow_mindwire.lexora.client import LexoraHTTPError, LexoraTimeoutError

    ok = _FakeLexora(
        [
            LexoraTimeoutError("t"),
            LexoraHTTPError("5", status_code=502),
            LexoraHTTPError("conn"),
            _echo,
        ]
    )
    _run(ok, tmp_path, 2)  # 3 transport failures are not a format failure
    with pytest.raises(labeller.LabelStopError, match="retries exhausted"):
        _run(_FakeLexora([LexoraTimeoutError("t")] * 4), tmp_path / "b", 2)
    with pytest.raises(labeller.LabelStopError, match="non-retryable"):
        _run(_FakeLexora([LexoraHTTPError("bad", status_code=400)]), tmp_path / "c", 2)


def test_resume_skips_labelled_keys(tmp_path: Path) -> None:
    _run(_FakeLexora([_echo]), tmp_path, 3)
    fake = _FakeLexora([_echo])
    _run(fake, tmp_path, 5)
    assert [i["round_index"] for i in _items_sent(fake.sent[0])] == [3, 4]


def test_no_naysayer_preamble_and_no_other_outputs_are_sent(tmp_path: Path) -> None:
    import asyncio

    from spirrow_mindwire.naysayer.principles import build_preamble

    prompt = (ROOT / "eval" / "tierc" / "label_prompt.md").read_text(encoding="utf-8")
    rubric = (ROOT / "eval" / "tierc" / "RUBRIC.md").read_text(encoding="utf-8")
    system = labeller.system_prompt(prompt, rubric)
    fake = _FakeLexora([_echo])
    asyncio.run(
        labeller.label_all(
            client=fake,
            labeller="frontier-tier",
            materials=_materials(2),
            system=system,
            out_dir=tmp_path,
            sleep=_nosleep,
        )
    )
    sent = "\n".join(m.content for m in fake.sent[0])
    preamble = build_preamble()
    assert preamble not in sent
    assert preamble.splitlines()[0] not in sent
    item = _items_sent(fake.sent[0])[0]
    assert "decision" not in item and "label" not in item and "gate_result" not in item
    assert rubric in sent


def test_max_batches_bounds_a_run_and_resume_finishes_it(tmp_path: Path) -> None:
    import asyncio

    def go(fake: _FakeLexora, max_batches: int | None) -> Any:
        return asyncio.run(
            labeller.label_all(
                client=fake,
                labeller="naysayer-tier",
                materials=_materials(12),
                system="SYS",
                out_dir=tmp_path,
                batch_size=5,
                sleep=_nosleep,
                max_batches=max_batches,
            )
        )

    first = _FakeLexora([_echo, _echo, _echo])
    stats = go(first, 1)
    assert len(first.sent) == 1 and stats["batches"] == 1 and stats["remaining"] == 7
    rest = _FakeLexora([_echo, _echo])
    stats = go(rest, None)
    assert stats["batches"] == 2 and stats["remaining"] == 0
    rows = _label_lines(tmp_path / "labels.naysayer-tier.jsonl")
    assert len(rows) == 12 and sorted({r["batch"] for r in rows}) == [0, 1, 2]
    with pytest.raises(labeller.LabelStopError, match="max_batches"):
        go(_FakeLexora([]), 0)


def test_cli_refuses_existing_label_file_without_resume(tmp_path: Path) -> None:
    for name in ("label_prompt.md", "RUBRIC.md"):
        (tmp_path / name).write_text("x", encoding="utf-8")
    (tmp_path / "materials.jsonl").write_text("", encoding="utf-8")
    (tmp_path / "labels.frontier-tier.jsonl").write_text(
        json.dumps({"thread_id": "T", "round_index": 0}) + "\n", encoding="utf-8"
    )
    rc = labeller.main(["--labeller", "frontier-tier", "--dir", str(tmp_path)])
    assert rc == 1
    assert not (tmp_path / "label_runs.jsonl").exists()  # nothing was sent, nothing logged


def test_labeller_names_follow_msg_4245() -> None:
    assert labeller.LABELLERS == {"naysayer-tier": "naysayer", "frontier-tier": "frontier"}
    assert "labels.frontier-tier.jsonl" in labeller.LOCKED_FILES


def _lock_dir(tmp_path: Path, frontier_sha: str | None = None) -> Path:
    for name in ("label_prompt.md", "RUBRIC.md", "fixture.jsonl", "label_runs.jsonl"):
        (tmp_path / name).write_text("x\n" if name.endswith(".md") else "", encoding="utf-8")
    mats = [{"thread_id": "T", "round_index": i} for i in range(3)]
    (tmp_path / "materials.jsonl").write_text(
        "".join(json.dumps(m) + "\n" for m in mats), encoding="utf-8"
    )
    sha = labeller.sha256_text(labeller.system_prompt("x\n", "x\n"))
    for who, (backend, model) in {
        "naysayer-tier": ("gemini", "g-1"),
        "frontier-tier": ("frontier", "claude-fable-5-1"),
    }.items():
        use = frontier_sha if (who == "frontier-tier" and frontier_sha) else sha
        rows = [{**m, "backend": backend, "model": model, "prompt_sha256": use} for m in mats]
        (tmp_path / f"labels.{who}.jsonl").write_text(
            "".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8"
        )
    return tmp_path


def test_lock_records_row_provenance(tmp_path: Path) -> None:
    manifest = labeller.write_lock(_lock_dir(tmp_path))
    fr = manifest["labellers"]["frontier-tier"]
    assert fr == {
        "tier": "frontier",
        "rows": 3,
        "backends": ["frontier"],
        "models": ["claude-fable-5-1"],
    }
    assert set(manifest["sha256"]) == set(labeller.LOCKED_FILES)


def test_lock_refuses_rows_labelled_under_another_prompt(tmp_path: Path) -> None:
    with pytest.raises(labeller.LabelStopError, match="prompt sha"):
        labeller.write_lock(_lock_dir(tmp_path, frontier_sha="other"))


def test_committed_eval_jsonl_files_are_strict_jsonl() -> None:
    """Every committed ``eval/tierc/**/*.jsonl`` line must be a JSON value (PR #347 gate).

    ``decider_replay.iter_fixture`` tolerates ``#`` comments, but ``jq`` and a plain
    ``json.loads(line)`` do not; a ``.jsonl`` file in the repo must parse with either.

    Only tracked files count, so untracked leftovers in a working tree are never judged. With no
    tracked ``.jsonl`` under ``eval/tierc`` (the code-only PR, before the data PR lands) there is
    nothing to check and the test passes (msg-4289 condition 1).
    """
    tracked = subprocess.run(
        ["git", "ls-files", "--", "eval/tierc"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=True,
    )
    files = [ROOT / name for name in tracked.stdout.split() if name.endswith(".jsonl")]
    for path in files:
        with path.open("r", encoding="utf-8") as fh:
            for lineno, line in enumerate(fh, start=1):
                assert line.strip(), f"{path}:{lineno}: blank line in JSONL"
                json.loads(line)


# --- T-decider-tierc-fulltext-eval (Bohr msg-4311 / msg-4313 / msg-4318): --head-m -------------

LONG = "L" * 1200 + "\n\nTIER-C: scope\nNEXT: human"


def _long_thread() -> list[Any]:
    return [
        _msg(1, "Fermi", "P" * 900 + "\n\nNEXT: Bohr"),
        _msg(2, "Bohr", "design\n\nNEXT: Einstein", role="proposer"),
        _msg(3, "Einstein", "ok\n\nNEXT: Bohr", role="naysayer"),
        _msg(4, "Bohr", LONG, role="proposer"),
        _msg(5, "Heisenberg", "FUTURE-ONLY-TEXT\n\nNEXT: Bohr", role="implementer"),
    ]


def _outputs(threads: list[Any], head_m: int | None) -> list[dict[str, Any]]:
    kw = {} if head_m is None else {"head_m": head_m}
    fixture: list[dict[str, Any]] = builder.build_outputs(threads, {}, **kw)[1]
    return fixture


def _lines(rows: list[dict[str, Any]]) -> list[str]:
    return [builder._fixture_line(r) for r in rows]


def test_head_m_500_is_byte_identical_to_the_default_fixture() -> None:
    """msg-4313 test 1: ``head_m=500`` reproduces the original (live) fixture byte for byte."""
    threads = [("p", "T-x", _thread()), ("p", "T-long", _long_thread())]
    assert _lines(_outputs(threads, 500)) == _lines(_outputs(threads, None))


def test_head_m_8000_differs_only_in_the_escalations_two_fields() -> None:
    """msg-4313 test 2: only ``head_summary`` and ``recent_events[0].body_head`` change."""
    threads = [("p", "T-long", _long_thread())]
    (old,) = _outputs(threads, None)
    (new,) = _outputs(threads, 8000)
    assert sorted(f for f in set(old) | set(new) if old.get(f) != new.get(f)) == [
        "head_summary",
        "recent_events",
    ]
    assert new["head_summary"] == LONG and len(old["head_summary"]) == 500
    assert new["recent_events"][1:] == old["recent_events"][1:]
    assert len(new["recent_events"]) == len(old["recent_events"])
    e0_old, e0_new = old["recent_events"][0], new["recent_events"][0]
    assert {k for k in e0_old if e0_old[k] != e0_new[k]} == {"body_head"}
    # the earlier long message stays at the live 500 (msg-4311: only the escalation widens)
    assert all(len(e["body_head"]) <= 500 for e in new["recent_events"][1:])


@pytest.mark.parametrize("head_m", [None, 500, 8000, 50])
def test_escalation_invariant_on_every_row(head_m: int | None) -> None:
    """msg-4313 test 3: ``head_summary == recent_events[0].body_head`` and ev0 is the escalation."""
    rows = _outputs([("p", "T-x", _thread()), ("p", "T-long", _long_thread())], head_m)
    assert rows
    for r in rows:
        assert r["head_summary"] == r["recent_events"][0]["body_head"]
        assert r["recent_events"][0]["msg_id"] == r["msg_id"]


def test_short_escalation_request_is_byte_identical() -> None:
    """msg-4313 test 4: a ≤500-char escalation sends exactly the original ``/v1/decide`` body."""
    threads = [("p", "T-x", _thread())]
    olds, news = _outputs(threads, None), _outputs(threads, 8000)
    assert olds and len(olds) == len(news)
    assert all(len(r["recent_events"][0]["body_head"]) < 500 for r in olds)
    assert _lines(news) == _lines(olds)
    old, new = olds[0], news[0]
    s_old = state_builder(replay.parse_turn(old))
    s_new = state_builder(replay.parse_turn(new))
    req_old = build_decide_request(s_old, policy=POLICY_REPLAY_TIERC)
    req_new = build_decide_request(s_new, policy=POLICY_REPLAY_TIERC)
    assert json.dumps(req_new, sort_keys=True) == json.dumps(req_old, sort_keys=True)


def test_fulltext_for_rebuilds_exactly_the_kept_rows() -> None:
    threads = [("p", "T-x", _thread()), ("p", "T-long", _long_thread())]
    fixture = _outputs(threads, None)
    keep = [builder._entry(r) for r in fixture]
    rows = builder.fulltext_for(
        corrections={"keep": keep}, threads=threads, current_roster={}, head_m=8000
    )
    assert [(r["thread_id"], r["round_index"]) for r in rows] == [
        (e["thread_id"], e["round_index"]) for e in keep
    ]
    with pytest.raises(ValueError, match="not rebuilt"):
        builder.fulltext_for(
            corrections={"keep": [*keep, {"thread_id": "T-none", "round_index": 0}]},
            threads=threads,
            current_roster={},
            head_m=8000,
        )


def test_head_m_must_be_positive() -> None:
    msgs = _thread()
    with pytest.raises(ValueError, match="head_m"):
        builder.build_eval_row(
            project="p",
            thread_id="T-x",
            messages=msgs,
            head_index=3,
            current_roster={},
            now=msgs[3].timestamp,
            set_name="eval",
            head_m=0,
        )


# --- msg-4329: independent requests, interleave, no leak, stops -------------------------------

runner = _load("tierc_fulltext_run")


def _pair() -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    threads = [("p", "T-x", _thread()), ("p", "T-long", _long_thread())]
    return _outputs(threads, 8000), _outputs(threads, 500)


def test_plan_interleaves_each_row_and_is_seeded() -> None:
    keys = [("T-a", i) for i in range(40)]
    steps = runner.plan(keys, 7)
    assert steps == runner.plan(keys, 7)
    assert [s.key for s in steps] == [k for k in keys for _ in range(2)]
    for i in range(0, len(steps), 2):
        assert {steps[i].side, steps[i + 1].side} == {"full", "base"}
    firsts = {steps[i].side for i in range(0, len(steps), 2)}
    assert firsts == {"full", "base"}  # the coin is actually drawn per row


def test_check_plan_base_matches_original_and_no_cross_row_state() -> None:
    full, base = _pair()
    keys = [(r["thread_id"], r["round_index"]) for r in full]
    ev = runner.check_plan(full=full, base=base, original=base, steps=runner.plan(keys, 1))
    assert ev["base_equals_original"] == len(base)
    # the long escalation's full body really is longer than its base body
    long_key = next(k for k in keys if k[0] == "T-long")
    f = {(r["thread_id"], r["round_index"]): r for r in full}
    b = {(r["thread_id"], r["round_index"]): r for r in base}
    assert len(runner.request_body(f[long_key])) > len(runner.request_body(b[long_key]))


def test_check_plan_refuses_a_base_that_differs_from_the_original() -> None:
    full, base = _pair()
    tampered = [dict(r) for r in base]
    tampered[0]["head_summary"] = tampered[0]["head_summary"] + "x"
    keys = [(r["thread_id"], r["round_index"]) for r in full]
    with pytest.raises(AssertionError, match="differs from the original"):
        runner.check_plan(full=full, base=tampered, original=base, steps=runner.plan(keys, 1))


def _ok(**over: Any) -> dict[str, Any]:
    d: dict[str, Any] = {
        "outcome": "evaluated",
        "provider": "jev",
        "raw_answers": {k: {"type": "noul", "noul": 0.5} for k in runner.QUESTION_KEYS},
    }
    d.update(over)
    return d


def test_stop_on_missing_raw_answers() -> None:
    t = runner.Tally()
    runner.record_outcome(t, _ok())
    assert t.stopped is None
    runner.record_outcome(t, _ok(raw_answers={"incurs_cost": {}}))
    assert t.stopped and "raw_answers missing" in t.stopped


def test_stop_on_error_rate_over_10_percent_after_10_calls() -> None:
    t = runner.Tally()
    runner.record_outcome(t, _ok(outcome="transport_error", raw_answers=None))
    assert t.stopped is None  # 1/1 but fewer than 10 calls
    for _ in range(8):
        runner.record_outcome(t, _ok())
    assert t.stopped is None
    runner.record_outcome(t, _ok())  # 1/10 = 10%, not over
    assert t.stopped is None
    runner.record_outcome(t, _ok(outcome="transport_error", raw_answers=None))  # 2/11
    assert t.stopped and "error rate" in t.stopped


@pytest.mark.parametrize(
    "decision",
    [
        {"outcome": "no_verdict_null", "provider": "null", "raw_answers": None},
        {"outcome": "no_verdict_malformed", "provider": "jev", "raw_answers": {}},
        {"outcome": "evaluated", "provider": "llm", "raw_answers": {}},
    ],
)
def test_contract_mismatch_stops_at_once(decision: dict[str, Any]) -> None:
    t = runner.Tally()
    runner.record_outcome(t, decision)
    assert t.stopped and "contract mismatch" in t.stopped


# --- tierc_fulltext_report: the original AUC definition, paired bootstrap, change rates -------

ftr = _load("tierc_fulltext_report")


def _sc(g: float, s: float) -> dict[str, float]:
    return _answers(g, s)


def test_fulltext_auc_is_the_original_definition() -> None:
    truth = {("T", 0): "genuine", ("T", 1): "spurious", ("T", 2): "ambiguous"}
    scores = {("T", 0): _sc(0.9, 0.1), ("T", 1): _sc(0.1, 0.9), ("T", 2): _sc(0.0, 0.0)}
    keys = list(truth)
    assert ftr.auc_of(scores, truth, keys) == 1.0  # ambiguous left out
    pos = [sum(scores[("T", 0)][q] for q in ftr.rep.TIER_C_GENUINE_KEYS)]
    neg = [sum(scores[("T", 1)][q] for q in ftr.rep.TIER_C_GENUINE_KEYS)]
    assert ftr.auc_of(scores, truth, keys) == ftr.rep.auc(pos, neg)


def test_fulltext_bootstrap_same_input_has_zero_noise_delta() -> None:
    truth = {("T", i): ("genuine" if i % 2 else "spurious") for i in range(12)}
    s = {k: _sc(0.5 + (0.3 if v == "genuine" else 0.0) + k[1] / 100, 0.3) for k, v in truth.items()}
    ci = ftr.bootstrap({"orig": s, "base": s, "full": s}, truth, list(truth), n=200, seed=1)
    assert ci["Δ base-orig (noise)"] == (0.0, 0.0)
    assert ci["Δ full-orig"] == (0.0, 0.0)


def test_fulltext_change_counts_verdict_and_moved_answers() -> None:
    th = ftr.TierCThresholds()
    a, b = _sc(0.9, 0.1), _sc(0.1, 0.9)
    changed, moved, mean = ftr.change(a, b, th)
    assert changed and moved == 1.0 and mean > 0.5
    assert ftr.change(a, dict(a), th) == (False, 0.0, 0.0)


# --- PR-gate #352 finding 1: a failed attempt then a --resume retry -----------------------------


def _rec(key: tuple[str, int], decision: dict[str, Any]) -> dict[str, Any]:
    return {"thread_id": key[0], "round_index": key[1], "decision": decision}


def test_resume_retries_failed_rows_and_report_reads_the_retry(tmp_path: Path) -> None:
    ok = {
        "outcome": "evaluated",
        "provider": "jev",
        "raw_answers": {q.key: {"type": "noul", "noul": 0.5} for q in TIERC_QUESTIONS_V1},
    }
    failed = {"outcome": "transport_error", "raw_answers": None}
    a, b = ("T", 0), ("T", 1)
    path = _write_lines(tmp_path / "run.jsonl", [_rec(a, ok), _rec(b, failed)])
    assert runner.evaluated_keys(path) == {a}  # b is sent again on --resume
    assert runner.evaluated_keys(tmp_path / "absent.jsonl") == set()
    with pytest.raises(ValueError, match="1 rows missing"):
        ftr.load_scores(path, {a, b})  # b never succeeded
    _write_lines(path, [_rec(a, ok), _rec(b, failed), _rec(b, ok)])
    scores = ftr.load_scores(path, {a, b})
    assert set(scores) == {a, b}


# --- eval/tierc/fulltext-2026-09-28: data is what manifest.json says (msg-4332 / msg-4334) -------

FULLTEXT_DIR = ROOT / "eval" / "tierc" / "fulltext-2026-09-28"


# The four jsonl inputs carried chat bodies and left the public tree (msg-15041); manifest.json
# keeps their sha256 as the record, and the files still committed are checked against it.
FULLTEXT_REMOVED = {
    "fixture.fulltext.m8000.jsonl",
    "replay.full.jsonl",
    "replay.base.jsonl",
    "contract.full.out.jsonl",
}
FULLTEXT_KEPT = {"plan.json", "corrections-2026-09-28-roster-selection.json", "report.fulltext.md"}


def test_fulltext_manifest_sha256_matches_every_committed_file() -> None:
    """sha only (msg-4334): the report is not regenerated here, so the script may evolve."""
    manifest = json.loads((FULLTEXT_DIR / "manifest.json").read_text(encoding="utf-8"))
    files = manifest["files"]
    assert set(files) == FULLTEXT_REMOVED | FULLTEXT_KEPT
    for name in FULLTEXT_REMOVED:
        assert not (FULLTEXT_DIR / name).exists(), f"{name}: back in the public tree"
    for name in FULLTEXT_KEPT:
        entry = files[name]
        data = (FULLTEXT_DIR / name).read_bytes()
        assert b"\r" not in data, f"{name}: committed with CR"
        assert hashlib.sha256(data).hexdigest() == entry["sha256"], name
