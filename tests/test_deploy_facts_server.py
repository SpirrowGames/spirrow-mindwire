"""``mindwire-deploy-facts``: fixed deploy facts for the proposer only.

Thread ``T-guard-i-blocks-post-merge-readonly-checks``: Bohr msg-11536 (B'-1), human approval with
conditions 1 (fixed fields and commit ids only, no free text, pinned by test) and 2 (Bohr only).

Fake infrastructure values only (192.0.2.0/24, ``.invalid``, a made-up token shape).
"""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
from datetime import date
from pathlib import Path
from typing import Any

import pytest
from mcp.types import CallToolRequest, CallToolRequestParams, ListToolsRequest

from spirrow_mindwire.claude_code.tools.deploy_facts_server import (
    BAD_ARGUMENT_TEXT,
    DEPLOY_FACTS_ALLOWED_TOOLS,
    DEPLOY_FACTS_SERVER_NAME,
    DEPLOY_FACTS_TOOL_NAMES,
    EVENT_KIND_DEPLOY_FACTS_TOOL_CALL,
    LOGS_UNREADABLE_TEXT,
    MAX_RECORDS,
    OUTCOME_BAD_ARGUMENT,
    OUTCOME_OK,
    DeployFactsSources,
    build_deploy_facts_mcp_server,
    daemon_checkout_dir,
    deployed_contains,
    git_argv,
    parse_material_push_records,
)
from spirrow_mindwire.value_objects import Event, Role

TODAY = date(2026, 12, 8)
YESTERDAY = date(2026, 12, 7)

# Values that must never come back out of the server, whatever line they sit in.
SECRETS = (
    "192.0.2.77",
    "svc.example.invalid",
    "ghp_FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE1234",
    "C:/Users/someone/secret.txt",
    "hunter2",
    "lookup exploded",
    "rules list broke",
)

DEPLOY_FIELDS = {"time", "kind", "from_sha", "to_sha"}
PUSH_FIELDS = {
    "time",
    "outcome",
    "key",
    "stop_reason",
    "detail",
    "head",
    "rules_hash",
    "rules_commit",
    "rules_state",
    "rules_n",
}
RULES_SHA = "ab" * 32


def _p(ts: str, msg: str) -> str:
    return f"[{ts}] [wrapper] {msg}"


#: Each line's shape follows Write-Log in deploy/run-conductor-scheduled.ps1 and the sample lines in
#: tests/Test-DecisionComposerWiring.ps1; the free-text parts are filled with SECRETS.
LINES_YESTERDAY = [
    _p("2026-12-07 23:50:00+09:00", "deployed 1111111 -> 124e204 (3 commit(s), deps synced)"),
    _p("2026-12-07 23:55:00+09:00", "repo up to date (124e204)"),
    _p(
        "2026-12-07 23:56:00+09:00",
        "repo sync exited 1 — running whatever code is checked out. Output: "
        "fatal: http://svc.example.invalid/x 192.0.2.77 password=hunter2",
    ),
]
LINES_TODAY = [
    _p(
        "2026-12-08 09:00:00+09:00",
        "repo up to date (124e204); venv synced (deps_hash differed from the last successful sync)",
    ),
    # Looks like a deploy line, does not match: dropped, never echoed.
    _p("2026-12-08 09:01:00+09:00", "deployed 124e204 -> svc.example.invalid (1 commit(s))"),
    _p(
        "2026-12-08 09:02:00+09:00",
        "material push: spirrow-mindwire/T-x head=msg-777 replaced=False "
        "jev=absent (lookup failed: lookup exploded 192.0.2.77) "
        f"rules_hash={RULES_SHA} (rules_hash_error: C:/Users/someone/secret.txt) "
        "rules_snapshot=saved rules=sent(n=6) spawn_blocked=absent (42 ms) "
        "url=http://svc.example.invalid/v1 link=http://svc.example.invalid/l",
    ),
    _p(
        "2026-12-08 09:03:00+09:00",
        "material push FAILED (non-fatal): spirrow-mindwire/T-y head=msg-778 jev=absent "
        "rules_hash=absent rules=dropped (rules list broke) spawn_blocked=absent "
        "— HTTP 500 ghp_FAKEFAKEFAKEFAKEFAKEFAKEFAKEFAKE1234 head=msg-999 — 通知は継続",
    ),
    _p(
        "2026-12-08 09:04:00+09:00",
        "material push FAILED (rules rejected: HTTP 409 rules_mismatch; retrying without rules): "
        f"spirrow-mindwire/T-x head=msg-779 jev=present rules_hash={RULES_SHA} rules=sent(n=6) "
        'spawn_blocked=absent — {"detail": "svc.example.invalid password=hunter2"}',
    ),
    _p(
        "2026-12-08 09:05:00+09:00",
        "material push skipped: spirrow-mindwire/T-z — composer_status=error 192.0.2.77 ∴ 材料なし",
    ),
    # A push line whose key is not a key: dropped.
    _p("2026-12-08 09:06:00+09:00", "material push: http://svc.example.invalid/x head=msg-1"),
    "unrelated line with svc.example.invalid and hunter2",
]


def _logs(tmp_path: Path, today: list[str] | None = None) -> Path:
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / f"conductor-{YESTERDAY.isoformat()}.log").write_text(
        "\ufeff" + "\n".join(LINES_YESTERDAY) + "\n", encoding="utf-8"
    )
    (logs / f"conductor-{TODAY.isoformat()}.log").write_text(
        "\r\n".join(LINES_TODAY if today is None else today) + "\r\n", encoding="utf-8"
    )
    # Two days ago: outside the window, never read.
    (logs / "conductor-2026-12-06.log").write_text(
        _p("2026-12-06 10:00:00+09:00", "deployed 2222222 -> 3333333 (1 commit(s))"),
        encoding="utf-8",
    )
    return logs


def _sources(logs: Path, checkout: Path | None = None) -> DeployFactsSources:
    return DeployFactsSources(logs_dir=logs, checkout_dir=checkout, today=lambda: TODAY)


def _server(sources: DeployFactsSources, events: list[Event], runner: Any = None) -> Any:
    async def on_event(event: Event) -> None:
        events.append(event)

    kwargs: dict[str, Any] = {} if runner is None else {"git_runner": runner}
    return build_deploy_facts_mcp_server(sources, role=Role.PROPOSER, on_event=on_event, **kwargs)


def _call(server: Any, name: str, arguments: dict[str, Any]) -> Any:
    handler = server["instance"].request_handlers[CallToolRequest]
    request = CallToolRequest(
        method="tools/call", params=CallToolRequestParams(name=name, arguments=arguments)
    )
    return asyncio.run(handler(request)).root


def _payload(result: Any) -> Any:
    assert not result.isError, result.content[0].text
    return json.loads(result.content[0].text)


def _listed(server: Any) -> dict[str, Any]:
    handler = server["instance"].request_handlers[ListToolsRequest]
    tools = asyncio.run(handler(ListToolsRequest(method="tools/list"))).root.tools
    return {t.name: t for t in tools}


# --- shape of the server -------------------------------------------------------------------------


def test_server_is_in_process_and_lists_exactly_three_tools(tmp_path: Path) -> None:
    server = _server(_sources(tmp_path), [])
    assert server["type"] == "sdk"
    assert set(_listed(server)) == {
        "deploy_records",
        "material_push_records",
        "deployed_contains",
    }
    assert set(_listed(server)) == DEPLOY_FACTS_TOOL_NAMES
    assert DEPLOY_FACTS_ALLOWED_TOOLS == (
        "mcp__mindwire-deploy-facts__deploy_records",
        "mcp__mindwire-deploy-facts__deployed_contains",
        "mcp__mindwire-deploy-facts__material_push_records",
    )
    assert DEPLOY_FACTS_SERVER_NAME == "mindwire-deploy-facts"


def test_no_tool_takes_a_path(tmp_path: Path) -> None:
    """The log directory and the checkout come from the daemon; no argument can name a path."""
    tools = _listed(_server(_sources(tmp_path), []))
    declared = {name: set(t.inputSchema["properties"]) for name, t in tools.items()}
    assert declared == {
        "deploy_records": {"since"},
        "material_push_records": {"since", "key"},
        "deployed_contains": {"target_sha"},
    }


@pytest.mark.parametrize("role", [r for r in Role if r is not Role.PROPOSER])
def test_only_the_proposer_may_build_the_server(role: Role, tmp_path: Path) -> None:
    async def on_event(_e: Event) -> None:
        return None

    with pytest.raises(ValueError, match="proposer only"):
        build_deploy_facts_mcp_server(_sources(tmp_path), role=role, on_event=on_event)


# --- condition 1: fixed fields only, no free text -------------------------------------------------


def test_no_free_text_reaches_the_result(tmp_path: Path) -> None:
    """Human condition 1: whatever a log line carries, only fixed fields come back."""
    server = _server(_sources(_logs(tmp_path)), [])
    texts = [
        _call(server, "deploy_records", {}).content[0].text,
        _call(server, "material_push_records", {}).content[0].text,
        _call(server, "material_push_records", {"key": "spirrow-mindwire/T-x"}).content[0].text,
    ]
    for text in texts:
        for secret in SECRETS:
            assert secret not in text, secret
        assert "http" not in text and "HTTP" not in text and "—" not in text


def test_deploy_records_are_exactly_the_fixed_fields(tmp_path: Path) -> None:
    payload = _payload(_call(_server(_sources(_logs(tmp_path)), []), "deploy_records", {}))
    assert set(payload) == {"records", "truncated", "dropped_lines"}
    assert payload["records"] == [
        {
            "time": "2026-12-07T23:50:00+09:00",
            "kind": "deployed",
            "from_sha": "1111111",
            "to_sha": "124e204",
        },
        {
            "time": "2026-12-07T23:55:00+09:00",
            "kind": "up_to_date",
            "from_sha": None,
            "to_sha": "124e204",
        },
        {
            "time": "2026-12-08T09:00:00+09:00",
            "kind": "up_to_date",
            "from_sha": None,
            "to_sha": "124e204",
        },
    ]
    assert all(set(r) == DEPLOY_FIELDS for r in payload["records"])
    assert payload["dropped_lines"] == 1  # the deploy line with a host where a sha should be
    assert payload["truncated"] is False


def test_material_push_records_are_exactly_the_fixed_fields(tmp_path: Path) -> None:
    payload = _payload(_call(_server(_sources(_logs(tmp_path)), []), "material_push_records", {}))
    assert payload["records"] == [
        {
            "time": "2026-12-08T09:02:00+09:00",
            "outcome": "pushed",
            "key": "spirrow-mindwire/T-x",
            "stop_reason": None,
            "detail": None,
            "head": "msg-777",
            "rules_hash": RULES_SHA,
            "rules_commit": None,
            "rules_state": "sent",
            "rules_n": 6,
        },
        {
            "time": "2026-12-08T09:03:00+09:00",
            "outcome": "failed",
            "key": "spirrow-mindwire/T-y",
            "stop_reason": None,
            "detail": None,
            "head": "msg-778",  # not msg-999 from the HTTP body snippet
            "rules_hash": "absent",
            "rules_commit": None,
            "rules_state": "dropped",
            "rules_n": None,
        },
        {
            "time": "2026-12-08T09:04:00+09:00",
            "outcome": "rules_rejected",
            "key": "spirrow-mindwire/T-x",
            "stop_reason": None,
            "detail": None,
            "head": "msg-779",
            "rules_hash": RULES_SHA,
            "rules_commit": None,
            "rules_state": "sent",
            "rules_n": 6,
        },
        {
            "time": "2026-12-08T09:05:00+09:00",
            "outcome": "skipped",
            "key": "spirrow-mindwire/T-z",
            "stop_reason": None,
            "detail": None,
            "head": None,
            "rules_hash": None,
            "rules_commit": None,
            "rules_state": None,
            "rules_n": None,
        },
    ]
    assert all(set(r) == PUSH_FIELDS for r in payload["records"])
    assert payload["dropped_lines"] == 1


def test_push_records_read_stop_reason_and_detail() -> None:
    """PR-A2 item 5 (Obj-20-1/20-2): new lines carry ``stop_reason=`` / ``detail=`` after the
    key; an old line in the same input reads both as ``None`` (nothing carries over from the line
    before it) and its other fields read as before. Two ``human`` details stay apart."""
    from spirrow_mindwire.claude_code.tools.deploy_facts_server import (
        parse_material_push_records,
    )

    lines = [
        _p(
            "2026-12-08 09:02:00+09:00",
            "material push: spirrow-mindwire/T-x stop_reason=human detail=pr_gate_unrouted "
            f"head=msg-777 replaced=False jev=present rules_hash={RULES_SHA} rules=sent(n=6) "
            "spawn_blocked=absent (42 ms) url=u link=l",
        ),
        _p(
            "2026-12-08 09:03:00+09:00",
            "material push: spirrow-mindwire/T-y head=msg-778 replaced=False jev=present "
            f"rules_hash={RULES_SHA} rules=sent(n=6) spawn_blocked=absent (42 ms) url=u link=l",
        ),
        _p(
            "2026-12-08 09:04:00+09:00",
            "material push FAILED (non-fatal): spirrow-mindwire/T-z stop_reason=human "
            "detail=pr_gate_escalated head=msg-779 jev=absent rules_hash=absent rules=absent "
            "spawn_blocked=absent — HTTP 500 x — 通知は継続",
        ),
        _p(
            "2026-12-08 09:05:00+09:00",
            "material push skipped: spirrow-mindwire/T-w stop_reason=round_cap detail=- "
            "— composer_status=error ∴ 材料なし",
        ),
    ]
    records = parse_material_push_records(lines, None, None)["records"]
    assert [(r["key"], r["stop_reason"], r["detail"]) for r in records] == [
        ("spirrow-mindwire/T-x", "human", "pr_gate_unrouted"),
        ("spirrow-mindwire/T-y", None, None),
        ("spirrow-mindwire/T-z", "human", "pr_gate_escalated"),
        ("spirrow-mindwire/T-w", "round_cap", None),
    ]
    assert [r["head"] for r in records] == ["msg-777", "msg-778", "msg-779", None]
    assert records[0]["rules_state"] == records[1]["rules_state"] == "sent"
    assert records[0]["rules_hash"] == records[1]["rules_hash"] == RULES_SHA


def test_material_push_key_and_since_filter(tmp_path: Path) -> None:
    server = _server(_sources(_logs(tmp_path)), [])
    by_key = _payload(_call(server, "material_push_records", {"key": "spirrow-mindwire/T-x"}))
    assert [r["head"] for r in by_key["records"]] == ["msg-777", "msg-779"]
    since = _payload(_call(server, "material_push_records", {"since": "2026-12-08T00:03:30Z"}))
    assert [r["outcome"] for r in since["records"]] == ["rules_rejected", "skipped"]
    deploys = _payload(_call(server, "deploy_records", {"since": "2026-12-08T00:00:00+09:00"}))
    assert [r["time"] for r in deploys["records"]] == ["2026-12-08T09:00:00+09:00"]


@pytest.mark.parametrize(
    "rest, expected",
    [
        # The PR-gate's example: the jev lookup error carries `rules=absent` before the real
        # `rules=sent(n=6)`. The rules field is withheld, never reported as absent.
        (
            "head=msg-777 replaced=False jev=absent (lookup failed: rules=absent ) "
            f"rules_hash={RULES_SHA} rules=sent(n=6) spawn_blocked=absent (1 ms) url=u link=l",
            ("msg-777", RULES_SHA, None, None),
        ),
        # The lookup error carries every field token, with its own `)` and an em dash.
        (
            "head=msg-777 replaced=False jev=absent (lookup failed: x) head=msg-1 "
            "rules_hash=absent rules=dropped (y) — z) "
            f"rules_hash={RULES_SHA} rules=sent(n=6) spawn_blocked=absent (1 ms) url=u link=l",
            ("msg-777", None, None, None),
        ),
        # The rules_hash error carries `rules=sent(n=99)` before the real `rules=absent`.
        (
            f"head=msg-777 replaced=False jev=present rules_hash={RULES_SHA} "
            "(rules_hash_error: boom rules=sent(n=99)) rules=absent spawn_blocked=absent "
            "(1 ms) url=u link=l",
            ("msg-777", RULES_SHA, None, None),
        ),
        # The HTTP body snippet after ` — ` carries conflicting tokens.
        (
            f"head=msg-777 jev=present rules_hash={RULES_SHA} rules=absent spawn_blocked=absent "
            "— HTTP 500 head=msg-9 rules_hash=absent rules=sent(n=3) — 通知は継続",
            ("msg-777", None, None, None),
        ),
        # A conflicting token without the leading space is not an anchor: the fields stay read.
        (
            "head=msg-777 replaced=False jev=absent (lookup failed: (rules=absent) "
            f"rules_hash={RULES_SHA} rules=sent(n=6) spawn_blocked=absent (1 ms) url=u link=l",
            ("msg-777", RULES_SHA, "sent", 6),
        ),
        # head is read at its one position only: not first, not read.
        (
            f"replaced=False head=msg-777 jev=present rules_hash={RULES_SHA} rules=absent",
            (None, RULES_SHA, "absent", None),
        ),
    ],
)
def test_a_field_token_inside_a_diagnostic_is_never_taken_for_the_field(
    rest: str, expected: tuple[Any, ...]
) -> None:
    """Gate round 1, objection 2: a token inside diagnostic text never becomes the field.

    A field whose position cannot be told apart from such text is null, not guessed.
    """
    line = _p("2026-12-08 09:02:00+09:00", "material push: spirrow-mindwire/T-x " + rest)
    payload = parse_material_push_records([line], None, None)
    (record,) = payload["records"]
    got = (record["head"], record["rules_hash"], record["rules_state"], record["rules_n"])
    assert got == expected


def test_only_yesterday_and_today_are_read(tmp_path: Path) -> None:
    payload = _payload(_call(_server(_sources(_logs(tmp_path)), []), "deploy_records", {}))
    assert "3333333" not in json.dumps(payload)


def test_records_are_bounded(tmp_path: Path) -> None:
    lines = [
        _p(f"2026-12-08 10:{i // 60:02d}:{i % 60:02d}+09:00", f"repo up to date ({i:07x})")
        for i in range(MAX_RECORDS + 5)
    ]
    payload = _payload(
        _call(_server(_sources(_logs(tmp_path, today=lines)), []), "deploy_records", {})
    )
    assert len(payload["records"]) == MAX_RECORDS
    assert payload["truncated"] is True
    assert payload["records"][-1]["to_sha"] == f"{MAX_RECORDS + 4:07x}"


@pytest.mark.parametrize(
    "tool_name, args",
    [
        ("deploy_records", {"since": "yesterday"}),
        ("deploy_records", {"since": "2026-12-08T09:00:00"}),  # no offset
        ("material_push_records", {"key": "../../etc"}),
        ("material_push_records", {"key": "p/t x"}),
        ("deployed_contains", {"target_sha": "HEAD"}),
        ("deployed_contains", {"target_sha": "--output=/tmp/x"}),
        ("deployed_contains", {"target_sha": "abc"}),
        ("deployed_contains", {"target_sha": "g" * 7}),
        ("deployed_contains", {"target_sha": "a" * 41}),
        ("deployed_contains", {"target_sha": "ABCDEF1"}),
    ],
)
def test_a_badly_shaped_argument_is_refused_without_running_anything(
    tool_name: str, args: dict[str, Any], tmp_path: Path
) -> None:
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:  # pragma: no cover
        calls.append(argv)
        raise AssertionError("git must not run for a refused argument")

    events: list[Event] = []
    result = _call(_server(_sources(_logs(tmp_path), tmp_path), events, runner), tool_name, args)
    assert result.isError
    assert result.content[0].text == BAD_ARGUMENT_TEXT
    assert calls == []
    assert [e.fields["outcome"] for e in events] == [OUTCOME_BAD_ARGUMENT]


def test_a_log_symlinked_out_of_the_directory_is_refused(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    outside = tmp_path / "outside.log"
    outside.write_text(_p("2026-12-08 09:00:00+09:00", "repo up to date (124e204)"))
    try:
        os.symlink(outside, logs / f"conductor-{TODAY.isoformat()}.log")
    except (OSError, NotImplementedError):
        pytest.skip("this host cannot create a symlink")
    result = _call(_server(_sources(logs), []), "deploy_records", {})
    assert result.isError
    assert result.content[0].text == LOGS_UNREADABLE_TEXT
    assert "124e204" not in result.content[0].text


def test_no_log_file_is_an_empty_answer(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    logs.mkdir()
    payload = _payload(_call(_server(_sources(logs), []), "deploy_records", {}))
    assert payload == {"records": [], "truncated": False, "dropped_lines": 0}


def test_each_call_emits_one_event_without_arguments_or_result(tmp_path: Path) -> None:
    events: list[Event] = []
    _call(_server(_sources(_logs(tmp_path)), events), "material_push_records", {"key": "p/t"})
    assert len(events) == 1
    assert events[0].kind == EVENT_KIND_DEPLOY_FACTS_TOOL_CALL
    assert set(events[0].fields) == {"author", "role", "tool", "outcome"}
    assert events[0].fields["tool"] == "material_push_records"
    assert events[0].fields["outcome"] == OUTCOME_OK
    assert events[0].fields["role"] == Role.PROPOSER.value


# --- deployed_contains ---------------------------------------------------------------------------


def _done(code: int, out: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args=[], returncode=code, stdout=out, stderr="")


def _checkout(tmp_path: Path) -> Path:
    root = tmp_path / "daemon"
    (root / ".git").mkdir(parents=True)
    return root


@pytest.mark.parametrize("code, expected", [(0, True), (1, False), (128, "unknown")])
def test_deployed_contains_runs_fixed_argv_only(code: int, expected: Any, tmp_path: Path) -> None:
    root = _checkout(tmp_path)
    head = "c" * 40
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return _done(0, head + "\n") if len(calls) == 1 else _done(code)

    result = deployed_contains(_sources(tmp_path, root), "124e204", runner)
    assert result == {"deployed_sha": head, "contains": expected}
    assert calls == [
        git_argv("git", root, "rev-parse", "--verify", "HEAD"),
        git_argv("git", root, "merge-base", "--is-ancestor", "124e204", head),
    ]
    assert all("fetch" not in argv for argv in calls)
    assert calls[0][:5] == ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C"]


def test_ancestry_is_checked_against_the_sha_it_returns(tmp_path: Path) -> None:
    """Gate round 1, objection 1: HEAD moving between the two git calls cannot mix two answers.

    HEAD is A when it is read; a deploy then fast-forwards it to B before the ancestry check; the
    target is B. The answer is about A, which does not contain B — never ``{A, true}``.
    """
    repo = tmp_path / "daemon"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "a")
    a = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "next")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "b")
    b = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "main")
    calls: list[list[str]] = []

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        done = subprocess.run(argv, capture_output=True, text=True, check=False)
        if len(calls) == 1:  # the deploy lands right after HEAD was read
            _git(repo, "merge", "-q", "--ff-only", "next")
        return done

    result = deployed_contains(_sources(tmp_path, repo), b, runner)
    assert _git(repo, "rev-parse", "HEAD") == b  # HEAD really moved between the two calls
    assert result == {"deployed_sha": a, "contains": False}
    assert calls[1][-2:] == [b, a]


def test_deployed_contains_without_a_checkout_is_unknown(tmp_path: Path) -> None:
    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:  # pragma: no cover
        raise AssertionError("no checkout, no git")

    assert deployed_contains(_sources(tmp_path, None), "124e204", runner) == {
        "deployed_sha": None,
        "contains": "unknown",
    }
    assert deployed_contains(_sources(tmp_path, tmp_path / "nope"), "124e204", runner) == {
        "deployed_sha": None,
        "contains": "unknown",
    }


def test_deployed_contains_never_echoes_git_output(tmp_path: Path) -> None:
    root = _checkout(tmp_path)

    def runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
        return _done(0, "fatal: C:/Users/someone/secret.txt 192.0.2.77\n")

    assert deployed_contains(_sources(tmp_path, root), "124e204", runner) == {
        "deployed_sha": None,
        "contains": "unknown",
    }


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.invalid",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.invalid",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, env=env, check=True, capture_output=True, text=True
    ).stdout.strip()


def test_deployed_contains_against_a_real_repository(tmp_path: Path) -> None:
    """End to end through the server with the real git runner and a throwaway repository."""
    repo = tmp_path / "daemon"
    repo.mkdir()
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "a")
    a = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "-c", "side")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "side")
    side = _git(repo, "rev-parse", "HEAD")
    _git(repo, "switch", "-q", "main")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "b")
    b = _git(repo, "rev-parse", "HEAD")

    server = _server(_sources(_logs(tmp_path), repo), [])
    for target, expected in ((a, True), (a[:7], True), (b, True), (side, False)):
        payload = _payload(_call(server, "deployed_contains", {"target_sha": target}))
        assert payload == {"deployed_sha": b, "contains": expected}, target
    missing = _payload(_call(server, "deployed_contains", {"target_sha": "0" * 40}))
    assert missing == {"deployed_sha": b, "contains": "unknown"}


def test_daemon_checkout_dir_is_this_package_checkout() -> None:
    found = daemon_checkout_dir()
    if found is not None:
        assert (found / ".git").exists()
        assert (found / "src" / "spirrow_mindwire").is_dir()


@pytest.mark.parametrize(
    "fragment",
    [
        '"[" + (Get-Date -Format "yyyy-MM-dd HH:mm:ssK") + "] [wrapper] $Message"',
        'Write-Log "deployed $($sync.from) -> $($sync.to) ($($sync.commits) commit(s)$depsNote)"',
        'Write-Log "repo up to date ($($sync.head))"',
        "repo up to date ($($sync.head)); venv synced (deps_hash differed from the last "
        'successful sync)"',
        'Write-Log "material push: $Key $stopNote head=$head replaced=$replaced',
        'Write-Log "material push FAILED (non-fatal): $Key $stopNote head=$head',
        'Write-Log "material push FAILED (rules rejected: HTTP $firstStatus $rejectCode; '
        "retrying without rules): $Key $stopNote head=$head",
        'Write-Log "material push skipped: $Key $stopNote — ',
        "$stopNote = \"stop_reason=$(if ($StopReason) { $StopReason } else { '-' }) "
        "detail=$(if ($Detail) { $Detail } else { '-' })\"",
        '$logPath = Join-Path $logDir ("conductor-" + (Get-Date -Format "yyyy-MM-dd") + ".log")',
    ],
)
def test_the_wrapper_still_writes_the_lines_this_parses(fragment: str) -> None:
    """If the wrapper's log format moves, this goes red instead of the parser silently dropping."""
    wrapper = Path(__file__).resolve().parents[1] / "deploy" / "run-conductor-scheduled.ps1"
    assert fragment in wrapper.read_text(encoding="utf-8")


def test_rules_commit_is_read_after_the_snapshot_token() -> None:
    """T9 (Bohr msg-11809 §2): ``rules_commit`` sits after ``rules_snapshot=``; the existing
    fields read the same with it present, and a copy in diagnostic text never replaces it."""
    from spirrow_mindwire.claude_code.tools.deploy_facts_server import (
        _push_fields,
        _rules_commit_field,
    )

    commit = "c" * 40
    rest = (
        f" head=msg-7 jev=present rules_hash={RULES_SHA} rules_snapshot=saved "
        f"rules_commit={commit} rules_origin=judged rules=sent(n=6) spawn_blocked=absent"
    )
    assert _rules_commit_field(rest) == commit
    assert _push_fields(rest) == ("msg-7", RULES_SHA, "sent", 6)
    no_snap = f" head=msg-7 jev=present rules_hash={RULES_SHA} rules_commit={commit} rules=absent"
    assert _rules_commit_field(no_snap) == commit
    assert _push_fields(no_snap) == ("msg-7", RULES_SHA, "absent", None)
    assert _rules_commit_field(f" head=msg-7 rules_hash={RULES_SHA} rules=absent") is None
    other = "d" * 40
    assert _rules_commit_field(f"{rest} — HTTP 500 rules_commit={other} rules=x") == commit
    assert _rules_commit_field(rest.replace(commit, "c" * 12)) is None


def test_a_sole_rules_commit_in_diagnostic_text_is_not_the_field() -> None:
    """#694 PR-gate round 1 Obj-2: a line whose structured run carries no commit, with a lone
    `` rules_commit=<40 hex>`` in its diagnostic tail, reads ``rules_commit=None`` — through the
    helper and through the record the tool returns."""
    from spirrow_mindwire.claude_code.tools.deploy_facts_server import (
        _rules_commit_field,
        parse_material_push_records,
    )

    commit = "c" * 40
    rest = (
        f" head=msg-7 jev=absent rules_hash=absent rules=absent spawn_blocked=absent"
        f" — HTTP 500 rules_commit={commit} rules=absent"
    )
    assert _rules_commit_field(rest) is None
    # A diagnostic inside the hash-error note breaks the run too.
    err = f" head=msg-7 rules_hash=absent (rules_hash_error: x rules_commit={commit}) rules=absent"
    assert _rules_commit_field(err) is None
    line = f"[2026-12-11 10:00:00Z] [wrapper] material push FAILED (non-fatal): proj/T-x{rest}"
    out = parse_material_push_records([line], None, None)
    assert out["dropped_lines"] == 0
    assert [r["rules_commit"] for r in out["records"]] == [None]


def test_a_complete_run_only_in_the_diagnostic_is_not_the_field() -> None:
    """#694 PR-gate round 2 Obj-1 (Bohr msg-12165): a legacy line with no structural token run,
    whose diagnostic after ` — ` carries a complete `` rules_hash=… rules_commit=… rules=`` run,
    reads ``rules_commit=None`` — through the helper and through the record the tool returns. A
    ` — ` inside the jev lookup-failed text before a structural run withholds it too (fail safe;
    since round 3 any lookup failure withholds it, see the prefix-rule test below)."""
    from spirrow_mindwire.claude_code.tools.deploy_facts_server import (
        _rules_commit_field,
        parse_material_push_records,
    )

    commit = "c" * 40
    # (a) the gate's line: the only anchor is inside the HTTP diagnostic.
    legacy = (
        f" head=msg-7 jev=absent — HTTP 500 rules_hash=aaaaaaaa rules_commit={commit} rules=absent"
    )
    assert _rules_commit_field(legacy) is None
    line = f"[2026-11-20 10:00:00Z] [wrapper] material push FAILED (non-fatal): proj/T-x{legacy}"
    out = parse_material_push_records([line], None, None)
    assert out["dropped_lines"] == 0
    assert [r["rules_commit"] for r in out["records"]] == [None]
    # (b) a boundary inside the jev lookup-failed text, before a structural run: withheld.
    jev = (
        f" head=msg-7 jev=absent (lookup failed: a — b) rules_hash={RULES_SHA}"
        f" rules_commit={commit} rules=absent"
    )
    assert _rules_commit_field(jev) is None
    # A structural run before the boundary is still read.
    ok = (
        f" head=msg-7 jev=present rules_hash={RULES_SHA} rules_commit={commit} rules=absent"
        " — HTTP 500 x"
    )
    assert _rules_commit_field(ok) == commit


def test_rules_commit_is_read_only_after_the_closed_vocabulary_prefix() -> None:
    """#694 PR-gate round 3 Obj-1 (Bohr msg-12188): the run is read only right after
    ``head=msg-N[ replaced=<x>] jev=present|absent``. A complete run inside a Jev lookup error
    is withheld — through the helper and through the record the tool returns."""
    from spirrow_mindwire.claude_code.tools.deploy_facts_server import (
        _rules_commit_field,
        parse_material_push_records,
    )

    commit = "c" * 40
    # (a) the gate's round 3 line: the only run is inside the Jev lookup error.
    lookup = (
        f" head=msg-7 jev=absent (lookup failed: x rules_hash=aaaaaaaa rules_commit={commit}"
        " rules=absent) — HTTP 500"
    )
    assert _rules_commit_field(lookup) is None
    line = f"[2026-12-14 10:00:00Z] [wrapper] material push FAILED (non-fatal): proj/T-x{lookup}"
    out = parse_material_push_records([line], None, None)
    assert out["dropped_lines"] == 0
    assert [r["rules_commit"] for r in out["records"]] == [None]
    # A real lookup failure before a real run is withheld too (accepted cost, fail safe).
    real_lookup = (
        f" head=msg-7 jev=absent (lookup failed: timeout) rules_hash={RULES_SHA}"
        f" rules_commit={commit} rules=absent spawn_blocked=absent — HTTP 500 x"
    )
    assert _rules_commit_field(real_lookup) is None
    # (b) a real-shaped FAILED (non-fatal) line with jev=present and a real run is read.
    other = "d" * 40
    failed = (
        f" head=msg-7 jev=present rules_hash={RULES_SHA} rules_snapshot=saved"
        f" rules_commit={other} rules_origin=judged rules=sent(n=6) spawn_blocked=absent"
        " — HTTP 500 x — 通知は継続"
    )
    assert _rules_commit_field(failed) == other
    line = f"[2026-12-14 10:00:00Z] [wrapper] material push FAILED (non-fatal): proj/T-x{failed}"
    out = parse_material_push_records([line], None, None)
    assert [r["rules_commit"] for r in out["records"]] == [other]
    # The pushed form, with replaced=, is read.
    pushed = (
        f" head=msg-7 replaced=True jev=present rules_hash={RULES_SHA}"
        f" rules_commit={other} rules=sent(n=6) spawn_blocked=absent (12 ms) url=u link=l"
    )
    assert _rules_commit_field(pushed) == other
    # (c) a head that is not msg-N is withheld.
    dash = f" head=- jev=present rules_hash={RULES_SHA} rules_commit={other} rules=absent"
    assert _rules_commit_field(dash) is None


@pytest.mark.parametrize(
    ("head", "ok"),
    [
        ("msg-7", True),
        ("msg-123456789012", True),
        ("msg-1234567890123", False),
        ("msg-", False),
        ("msg-x", False),
        ("-", False),
        ("MSG-7", False),
    ],
)
def test_head_and_rules_commit_accept_the_same_message_ids(head: str, ok: bool) -> None:
    """#694 PR-gate round 4 advisory (Bohr msg-12211): ``head`` and ``rules_commit`` are read
    behind one shared message-id fragment, so for the same line they accept or reject together."""
    from spirrow_mindwire.claude_code.tools.deploy_facts_server import (
        _push_fields,
        _rules_commit_field,
    )

    commit = "e" * 40
    rest = f" head={head} jev=present rules_hash={RULES_SHA} rules_commit={commit} rules=absent"
    assert (_push_fields(rest)[0] == head) is ok
    assert (_rules_commit_field(rest) == commit) is ok
