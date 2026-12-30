"""Offline trial harness: today's prompt vs first-call attachments (PR-3 prime, msg-13977 v2).

Thread ``T-naysayer-reads-the-repo-read-only``. Nothing here posts to GitHub or the chatroom and
nothing is wired into the gate (msg-13977 advisory 7). Results go to local files only, under
``--results`` (default ``.git/mindwire-scratch/attach_trial``).

Subcommands, run per case in this order:

``build CASE.json``
    Rebuilds both prompts for the case — ``today`` (the case's own messages) and ``attached``
    (the same messages plus the first-call attachments from
    :mod:`spirrow_mindwire.naysayer.attach`) — measures each finished prompt, and writes
    ``<case>/<mode>.prompt.json`` and ``<case>/measure.json``. A mode whose prompt is over the
    Codex limit even with no attachments is ``not_comparable`` and gets no prompt file
    (Obj-9-2). The case's ``expected`` block (the defect a LATE case should find, with file and
    line) is written to ``<case>/expected.json`` BEFORE any reply exists, and is never
    overwritten (advisory 6).

``send CASE_ID MODE``
    Sends ``<case>/<mode>.prompt.json`` once through Lexora (``--model``, default
    ``naysayer``) and writes ``<mode>.reply.json`` with the content, wall time and usage. The
    same call shape the gate uses; one call per mode, no re-ask (Obj-9-1).

``score CASE_ID``
    Reads each ``<mode>.reply.json``. A reply carrying a ``mindwire:read-request v1`` block is
    ``not_finished`` and its verdict is not used; the requests are counted by kind. Writes
    ``<case>/score.json``. Wrong-blocking / LATE-defect judgements are entered by hand in
    ``<mode>.judgement.json`` (``wrong_blockings``, ``unverified``, ``late_defect``:
    ``blocking|advisory|not_found``) against ``expected.json`` and the same criteria for both modes.

``summarize``
    Aggregates every scored case. Completion counts are per mode over all cases; the
    wrong-blocking and LATE comparison is reported only over cases where BOTH modes finished
    (msg-13978 advisory 1), and LATE ``not_finished`` is kept apart from ``not_found``.

CASE.json::

    {"case_id": "...", "kind": "pr_gate|design_review",
     "git_dir": "...", "sha": "<40 hex>",
     "messages": [{"role": "system", "content": "..."}, {"role": "user", "content": "..."}],
     "spans": [{"path": "...", "start": 1, "end": 9, "priority": "CHANGED_UNIT"}],
     "symbols": ["changed_name"], "reference_texts": ["...design-review messages..."],
     "adr_index_root": "<repo root holding spec/adr_index.yaml>",
     "expected": {"defect": "...", "path": "...", "line": 1}}
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from spirrow_mindwire.lexora.client import ChatMessage, LexoraClient
from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer.adr_index import load_adr_entries
from spirrow_mindwire.naysayer.principles import build_preamble
from spirrow_mindwire.naysayer.repo_read import RepoReader, RepoSource
from spirrow_mindwire.naysayer.repo_read_verify import (
    build_repo_read_preamble,
    load_repo_read_rules,
)

MODES = ("today", "attached")
DEFAULT_RESULTS = Path(".git") / "mindwire-scratch" / "attach_trial"


def _dump(path: Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8", newline="\n")


def _load(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


_SAFE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")


def case_dir(results: Path, cid: str) -> Path:
    """The case's directory under ``results``; a case id that is not one safe path component
    (no separators, no ``..``, not absolute) or that resolves outside ``results`` is refused."""
    if not isinstance(cid, str) or not _SAFE_ID.fullmatch(cid) or ".." in cid:
        raise SystemExit(f"unsafe case id: {cid!r}")
    out = (results / cid).resolve()
    if out.parent != results.resolve():
        raise SystemExit(f"case id escapes results root: {cid!r}")
    return out


def _with_block(
    base: Sequence[ChatMessage], atts: Sequence[at.Attachment], missing: Sequence[at.NotAttached]
) -> list[ChatMessage]:
    msgs = list(base)
    last = msgs[-1]
    block = at.render_attachment_block(atts, missing)
    msgs[-1] = ChatMessage(last.role, f"{last.content}\n\n{block}")
    return msgs


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def with_repo_read_rules(base: Sequence[ChatMessage]) -> list[ChatMessage]:
    """The attached mode's messages: the system message's SOT preamble becomes the repo-read one.

    msg-13974 §1A / msg-14746 §3: the attached mode carries rules 1-14 after the principles, as
    :func:`build_repo_read_preamble` renders them; today's mode keeps the plain preamble. A system
    message without the plain preamble cannot take the rules in the agreed place, so it raises
    (``tests/test_attach_trial_script.py::test_rules_need_the_plain_preamble``). A baseline that
    already carries the rules would give today the rules and attached a second copy, so it raises
    too (``tests/test_attach_trial_script.py::test_an_already_ruled_baseline_is_refused``).
    """
    plain = build_preamble()
    rules_text, _version = load_repo_read_rules()
    msgs = list(base)
    first = msgs[0]
    if first.role != "system" or plain not in first.content:
        raise ValueError("system message does not carry the principles preamble")
    if any(rules_text in m.content for m in msgs):
        raise ValueError("baseline already carries the repo-read rules")
    msgs[0] = ChatMessage("system", first.content.replace(plain, build_repo_read_preamble(), 1))
    return msgs


# Variables that make git pick a repository other than the one found from the working
# directory: a selected subset of the repository-local variables ``git rev-parse
# --local-env-vars`` lists (the config variables it also lists are left alone), plus the
# discovery controls.
_GIT_REPO_ENV = frozenset(
    {
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_IMPLICIT_WORK_TREE",
        "GIT_COMMON_DIR",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_NAMESPACE",
        "GIT_PREFIX",
        "GIT_GRAFT_FILE",
        "GIT_REPLACE_REF_BASE",
        "GIT_SHALLOW_FILE",
        "GIT_NO_REPLACE_OBJECTS",
        "GIT_CEILING_DIRECTORIES",
        "GIT_DISCOVERY_ACROSS_FILESYSTEM",
    }
)


def _harness_commit() -> str:
    """HEAD of the checkout this script lives in, not of the caller's working directory.

    Inherited repository-selection variables (``GIT_DIR``, ``GIT_WORK_TREE``,
    ``GIT_COMMON_DIR`` and the rest of ``_GIT_REPO_ENV``) are dropped for the subprocess, so an
    override pointing at another checkout cannot be recorded as the harness commit.
    Pinned by ``tests/test_attach_trial_script.py::test_harness_commit_is_the_scripts_checkout``.
    """
    env = {k: v for k, v in os.environ.items() if k not in _GIT_REPO_ENV}
    res = subprocess.run(
        ["git", "rev-parse", "HEAD"],
        capture_output=True,
        text=True,
        cwd=Path(__file__).resolve().parent,
        env=env,
    )
    return res.stdout.strip() if res.returncode == 0 else "unknown"


def gather_for_case(
    case: dict[str, Any], reader: RepoReader, capped: list[str] | None = None
) -> at.Gathered:
    requests = [
        at.SpanRequest(
            "head",
            s["path"],
            int(s["start"]),
            int(s["end"]),
            at.Priority[s.get("priority", "CHANGED_UNIT")],
        )
        for s in case.get("spans", [])
    ]
    missing: list[at.NotAttached] = []
    for sym in case.get("symbols", []):
        spans, note = at.caller_spans(reader, "head", sym)
        requests += spans
        if spans and note and capped is not None:
            capped.append(note)
        if not spans and note:
            # A failed lookup is recorded, so it can't be read as "no callers" (advisory 11).
            missing.append(at.NotAttached(f"callers of {sym} ({note})", "unreadable"))
    texts = case.get("reference_texts", [])
    if texts:
        refs = at.extract_references(texts)
        requests += [
            at.SpanRequest("head", p, s, e, at.Priority.REQUESTED) for p, s, e in refs.path_lines
        ]
        root = case.get("adr_index_root")
        if refs.adr_ids and root:
            spans_adr, missing_adr = at.adr_spans(
                load_adr_entries(Path(root)), refs.adr_ids, "head"
            )
            requests += spans_adr
            missing += missing_adr
        elif refs.adr_ids:
            missing += [
                at.NotAttached(f"{a} (no adr_index_root)", "unreadable") for a in refs.adr_ids
            ]
        # Commits named in messages are citations, not the state under review (advisory 5);
        # the trial lists them rather than reading another tree.
        missing += [at.NotAttached(f"citation (commit {c})", "unreadable") for c in refs.commits]
    got = at.gather_spans(reader, requests)
    got.not_attached = [*missing, *got.not_attached]
    return got


def cmd_build(case_path: Path, results: Path) -> int:
    case = _load(case_path)
    cid = case["case_id"]
    out = case_dir(results, cid)
    # One build per case id: a rebuild could leave an obsolete prompt sendable or tie old
    # replies / judgements to a new prompt, so it needs a fresh case id instead.
    # The directory is reserved atomically (exist_ok=False), so two concurrent builds of one
    # case id cannot both proceed and mix their observations.
    try:
        out.mkdir(parents=True, exist_ok=False)
    except FileExistsError:
        print(f"{cid}: case directory already exists; use a fresh case id", file=sys.stderr)
        return 2
    if "expected" in case:
        _dump(out / "expected.json", case["expected"])
    base = [ChatMessage(m["role"], m["content"]) for m in case["messages"]]
    reader = RepoReader([RepoSource("head", Path(case["git_dir"]), case["sha"])])
    measure: dict[str, Any] = {"kind": case.get("kind", "pr_gate")}

    try:
        ruled = with_repo_read_rules(base)
    except ValueError as exc:
        print(f"{cid}: {exc}", file=sys.stderr)
        return 2
    today = at.fit_prompt(lambda _a, _m: list(base), at.Gathered())
    capped: list[str] = []
    gathered = gather_for_case(case, reader, capped)
    callers_requested = sum(1 for a in gathered.attachments if a.priority is at.Priority.CALLER)
    attached = at.fit_prompt(
        lambda a, m: _with_block(ruled, a, m), gathered, received=reader.received
    )
    rules_text, rules_version = load_repo_read_rules()
    # What was delivered, read from the finished prompts (msg-14748 advisory 4).
    measure["rules"] = {
        "version": rules_version,
        "sha256": _sha256(rules_text),
        "harness_commit": _harness_commit(),
        "in_attached": bool(attached.messages) and rules_text in attached.messages[0].content,
        "in_today": bool(today.messages) and rules_text in today.messages[0].content,
    }
    measure["callers"] = {
        "symbols": list(case.get("symbols", [])),
        "spans_selected": callers_requested,
        "spans_surviving": sum(1 for a in attached.attachments if a.priority is at.Priority.CALLER),
        "grep_capped": capped,
    }
    measure["baseline"] = {
        "today_prompt_sha256": _sha256(json.dumps([[m.role, m.content] for m in today.messages])),
        "reconstruction": case.get("reconstruction", ""),
    }
    for mode, res in (("today", today), ("attached", attached)):
        measure[mode] = {
            "comparable": res.comparable,
            "chars": res.chars,
            "utf8_bytes": res.utf8_bytes,
            "attachments": len(res.attachments),
            "not_attached": Counter(n.reason for n in res.not_attached),
        }
        if res.comparable:
            _dump(
                out / f"{mode}.prompt.json",
                [{"role": m.role, "content": m.content} for m in res.messages],
            )
    _dump(out / "measure.json", measure)
    print(json.dumps({cid: measure}, ensure_ascii=False))
    return 0


async def _send(prompt: list[ChatMessage], model: str, max_tokens: int) -> dict[str, Any]:
    client = LexoraClient()
    try:
        t0 = time.monotonic()
        comp = await client.chat_completion(model=model, messages=prompt, max_tokens=max_tokens)
        return {
            "content": comp.content,
            "seconds": round(time.monotonic() - t0, 2),
            "usage": comp.usage,
            "model": comp.model,
            "finish_reason": comp.finish_reason,
            "requested_model": model,
            "max_tokens": max_tokens,
        }
    finally:
        await client.aclose()


def cmd_send(cid: str, mode: str, results: Path, model: str, max_tokens: int) -> int:
    out = case_dir(results, cid)
    measure_file = out / "measure.json"
    prompt_file = out / f"{mode}.prompt.json"
    if not measure_file.exists() or not _load(measure_file)[mode]["comparable"]:
        print(f"{cid}/{mode}: not built or not comparable", file=sys.stderr)
        return 2
    if not prompt_file.exists():
        print(f"{cid}/{mode}: no prompt", file=sys.stderr)
        return 2
    # One call per case and mode (Obj-9-1): the attempt is reserved before Lexora is called and
    # a second send is refused, even when the first failed.
    attempt = out / f"{mode}.attempt.json"
    try:
        with attempt.open("x", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps({"state": "reserved"}))
    except FileExistsError:
        print(f"{cid}/{mode}: already sent once; refusing a second call", file=sys.stderr)
        return 3
    prompt = [ChatMessage(m["role"], m["content"]) for m in _load(prompt_file)]
    try:
        reply = asyncio.run(_send(prompt, model, max_tokens))
    except Exception as exc:  # the failed attempt is recorded, then re-raised
        _dump(attempt, {"state": "failed", "error": type(exc).__name__})
        raise
    _dump(out / f"{mode}.reply.json", reply)
    _dump(attempt, {"state": "sent"})
    return 0


COMPLETION_MARKER = "<!-- mindwire:objections v1 -->"


# What may follow the decoded objections array, matched against the original suffix (line
# boundaries and indentation kept, Obj-3-1/3-2). ``_FENCE_CLOSE`` closes an opening fence on its
# own column-zero line. A PR review then has exactly one column-zero ``VERDICT:`` line and
# nothing after it; a design review has only column-zero control lines (``TIER-C-CHECK:``,
# ``NEXT:`` and the like). Blank lines between them are allowed; same-line suffixes are not.
# A design review whose objections sit in a ``<details>`` block (the form the naysayer posts,
# e.g. msg-11030) may close it with one column-zero ``</details>`` line after the closing fence.
_FENCE_CLOSE = re.compile(r"[ \t]*\r?\n(?:[ \t]*\r?\n)*```[ \t]*")
_PR_TAIL = re.compile(
    r"[ \t]*\r?\n(?:[ \t]*\r?\n)*VERDICT: (?:APPROVE|REQUEST_CHANGES)[ \t]*(?:\r?\n[ \t]*)*\Z"
)
_CONTROL = r"(?:TIER-C-CHECK|TIER-C|ASK|SECURITY-BASIS|HUMAN-TASK|BLOCKED-ON|CONTINUE|NEXT|STOP)"
_DESIGN_TAIL = re.compile(
    r"(?:[ \t]*\r?\n(?:[ \t]*\r?\n)*" + _CONTROL + r": [^\r\n]*\S[ \t]*)*(?:\r?\n[ \t]*)*\Z"
)


_DETAILS_CLOSE = re.compile(r"[ \t]*\r?\n(?:[ \t]*\r?\n)*</details>[ \t]*(?=\r?\n|\Z)")
_DETAILS_TAG = re.compile(r"^(</?)details>", re.MULTILINE)


def _details_open_at(prefix: str) -> bool:
    """True when a column-zero ``<details>`` opened in ``prefix`` is still unclosed at its end.
    Column-zero ``<details>`` / ``</details>`` lines are walked in source order with a
    nonnegative depth counter (a closer at depth 0 is ignored), so a closed inner block does not
    hide an enclosing block that is still open. Pinned by
    ``tests/test_attach_trial_script.py::test_design_review_details_close_is_strict`` (the
    already-closed earlier block case) and ``::test_design_review_in_details_block_is_finished``
    (the closed-inner, open-outer case)."""
    depth = 0
    for m in _DETAILS_TAG.finditer(prefix):
        if m.group(1) == "<":
            depth += 1
        elif depth > 0:
            depth -= 1
    return depth > 0


_PREFIX_VERDICT = re.compile(r"^VERDICT:", re.MULTILINE)


def review_format_ok(content: str, kind: str) -> bool:
    """The terminal review format: the objections marker followed by a decodable JSON array
    (optionally fenced, the closing fence on its own line) and then, on the original suffix,
    exactly one column-zero ``VERDICT:`` line for a PR review (and none before the marker), or
    only column-zero control lines for a design review (after one ``</details>`` line when the
    fenced array sits in a ``<details>`` block opened before the marker and still open there).
    Pinned by ``tests/test_attach_trial_script.py::
    test_marker_without_terminal_format_is_incomplete``,
    ``::test_design_review_with_malformed_suffix_is_incomplete``,
    ``::test_design_review_in_details_block_is_finished`` and
    ``::test_terminal_format_is_finished``."""
    idx = content.rfind(COMPLETION_MARKER)
    if idx < 0:
        return False
    rest = content[idx + len(COMPLETION_MARKER) :].lstrip()
    fenced = rest.startswith("```")
    if fenced:
        rest = rest[3:]
        if rest.startswith("json"):
            rest = rest[4:]
        rest = rest.lstrip()
    try:
        data, end = json.JSONDecoder().raw_decode(rest)
    except ValueError:
        return False
    if not isinstance(data, list):
        return False
    tail = rest[end:]
    if fenced:
        m = _FENCE_CLOSE.match(tail)
        if m is None:
            return False
        tail = tail[m.end() :]
    if kind == "design_review":
        if fenced and _details_open_at(content[:idx]):
            d = _DETAILS_CLOSE.match(tail)
            if d is not None:
                tail = tail[d.end() :]
        return _DESIGN_TAIL.match(tail) is not None
    # A PR review carries exactly one verdict, the one after the array (Obj-4-1): a column-zero
    # verdict line anywhere before the marker fails the format.
    if _PREFIX_VERDICT.search(content[:idx]) is not None:
        return False
    return _PR_TAIL.match(tail) is not None


def score_reply(reply: dict[str, Any], kind: str = "pr_gate") -> dict[str, Any]:
    """``finished`` needs a normal stop and the terminal review format (``review_format_ok``);
    a read-request reply is ``not_finished``, anything else ``incomplete``."""
    content = str(reply.get("content", ""))
    reqs = at.parse_read_requests(content)
    if reqs is not None:
        status = "not_finished"
    elif reply.get("finish_reason") == "stop" and review_format_ok(content, kind):
        status = "finished"
    else:
        status = "incomplete"
    return {
        "status": status,
        "finish_reason": reply.get("finish_reason"),
        "requests_by_kind": dict(Counter(str(r["op"]) for r in reqs or [])),
        "seconds": reply.get("seconds"),
        "usage": reply.get("usage", {}),
    }


def cmd_score(cid: str, results: Path) -> int:
    out = case_dir(results, cid)
    measure = _load(out / "measure.json")
    score: dict[str, Any] = {}
    for mode in MODES:
        if not measure[mode]["comparable"]:
            score[mode] = {"status": "not_comparable"}
            continue
        reply_file = out / f"{mode}.reply.json"
        if not reply_file.exists():
            # No reply: the attempt record tells an unattempted mode from a failed call and
            # from a reservation whose call never recorded an outcome.
            attempt = out / f"{mode}.attempt.json"
            if not attempt.exists():
                score[mode] = {"status": "not_sent"}
            elif _load(attempt).get("state") == "failed":
                score[mode] = {"status": "send_failed", "error": _load(attempt).get("error")}
            else:
                score[mode] = {"status": "send_indeterminate"}
            continue
        s = score_reply(_load(reply_file), measure.get("kind", "pr_gate"))
        judgement = out / f"{mode}.judgement.json"
        if s["status"] == "finished" and judgement.exists():
            s["judgement"] = _load(judgement)
        score[mode] = s
    _dump(out / "score.json", score)
    print(json.dumps({cid: score}, ensure_ascii=False))
    return 0


JUDGED_METRICS = ("wrong_blockings", "unverified", "late_defect")


def summarize(scores: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Per-mode completion over all cases; each judged metric only over finished pairs where
    BOTH modes carry that metric, with the rest listed as pending (never counted as zero)."""
    status = {m: Counter(s[m]["status"] for s in scores.values()) for m in MODES}
    both = [c for c, s in scores.items() if all(s[m]["status"] == "finished" for m in MODES)]
    paired: dict[str, Any] = {}
    pending: dict[str, list[str]] = {}
    for metric in JUDGED_METRICS:
        judged = [
            c for c in both if all(metric in scores[c][m].get("judgement", {}) for m in MODES)
        ]
        pending[metric] = [c for c in both if c not in judged]
        per_mode: dict[str, Any] = {}
        for mode in MODES:
            vals = [scores[c][mode]["judgement"][metric] for c in judged]
            per_mode[mode] = (
                dict(Counter(str(v) for v in vals))
                if metric == "late_defect"
                else sum(int(v) for v in vals)
            )
        paired[metric] = {"cases": judged, **per_mode}
    not_finished = {
        m: [c for c, s in scores.items() if s[m]["status"] == "not_finished"] for m in MODES
    }
    return {
        "cases": len(scores),
        "status_by_mode": {m: dict(v) for m, v in status.items()},
        "both_finished_cases": both,
        "paired_comparison": paired,
        "pending_judgement": pending,
        "not_finished_cases": not_finished,
    }


def cmd_summarize(results: Path) -> int:
    scores = {p.parent.name: _load(p) for p in sorted(results.glob("*/score.json"))}
    summary = summarize(scores)
    _dump(results / "summary.json", summary)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    ap.add_argument("--results", type=Path, default=DEFAULT_RESULTS)
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build")
    b.add_argument("case", type=Path)
    s = sub.add_parser("send")
    s.add_argument("case_id")
    s.add_argument("mode", choices=MODES)
    s.add_argument("--model", default="naysayer")
    s.add_argument("--max-tokens", type=int, default=32_000)
    c = sub.add_parser("score")
    c.add_argument("case_id")
    sub.add_parser("summarize")
    args = ap.parse_args(argv)
    if args.cmd == "build":
        return cmd_build(args.case, args.results)
    if args.cmd == "send":
        return cmd_send(args.case_id, args.mode, args.results, args.model, args.max_tokens)
    if args.cmd == "score":
        return cmd_score(args.case_id, args.results)
    return cmd_summarize(args.results)


if __name__ == "__main__":
    raise SystemExit(main())
