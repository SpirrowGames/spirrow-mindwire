"""T45 PR3 interactive side: the ``SessionStart`` / ``SessionEnd`` hook (``source=hook``)."""

from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.hooks import session_declare as sd


class FakeMagickit:
    """A stand-in for Magickit + Conclair's write-once rules on hook rows (rules 2-5)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, Any]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        self.calls.append((name, dict(arguments)))
        if name == sd.TOOL_LIST:
            return {"status": "listed", "items": []}
        uuid = arguments["cc_session_uuid"]
        row = self.rows.get(uuid)
        fixed = ("source", "project", "identity", "instance_id", "embodiment", "host")
        if row is None:
            row = {k: arguments.get(k) for k in fixed}
            row.update(transcript_path=arguments.get("transcript_path"), ended_at=None)
            self.rows[uuid] = row
        else:
            for k in fixed:
                if arguments.get(k) != row[k]:
                    return {"status": "conflict", "field": k, "reason": "immutable"}
            if row["transcript_path"] is None:
                row["transcript_path"] = arguments.get("transcript_path")
        if arguments["kind"] == "end":
            if row["ended_at"] is not None:
                return {"status": "conflict", "field": "ended_at", "reason": "already_set"}
            row["ended_at"] = "now"
            row["end_reason"] = arguments.get("end_reason")
        if arguments["kind"] == "start":
            row["ended_at"] = None
            row["end_reason"] = None
        return {"status": "declared"}


ENV = {"MINDWIRE_MAGICKIT_MCP_URL": "http://magickit.invalid/mcp", "MINDWIRE_PROJECT": "proj"}


def _start(uuid: str = "u-1234567890", source: str = "startup") -> dict[str, Any]:
    return {
        "hook_event_name": "SessionStart",
        "session_id": uuid,
        "transcript_path": f"/home/x/.claude/projects/p/{uuid}.jsonl",
        "cwd": "/home/x",
        "source": source,
    }


def _end(uuid: str = "u-1234567890", reason: str = "logout") -> dict[str, Any]:
    return {"hook_event_name": "SessionEnd", "session_id": uuid, "reason": reason}


def _push(fake: FakeMagickit, hook_input: dict[str, Any], env: dict[str, str] = ENV) -> str:
    return asyncio.run(sd.push(hook_input, env, host="h1", caller_factory=lambda _url: fake))


def test_start_declares_a_hook_row_with_the_fixed_columns() -> None:
    fake = FakeMagickit()
    line = _push(fake, _start())
    assert "status=declared" in line
    name, args = fake.calls[0]
    assert name == "session_declare"
    assert args["kind"] == "start"
    assert args["source"] == "hook"
    assert args["embodiment"] == "terminal_coding_agent"
    assert args["host"] == "h1"
    assert args["transcript_path"].endswith("u-1234567890.jsonl")
    # started_at is never sent, so a re-declaration cannot hit started_at: immutable.
    assert "started_at" not in args
    assert "mindwire_session_id" not in args
    assert "thread_id" not in args


def test_identity_unset_is_declared_as_null() -> None:
    fake = FakeMagickit()
    _push(fake, _start())
    assert fake.calls[0][1]["identity"] is None


def test_identity_blank_is_null_and_set_is_passed() -> None:
    fake = FakeMagickit()
    _push(fake, _start("a"), {**ENV, "MINDWIRE_IDENTITY": "  "})
    _push(fake, _start("b"), {**ENV, "MINDWIRE_IDENTITY": "Takahito"})
    assert fake.calls[0][1]["identity"] is None
    assert fake.calls[1][1]["identity"] == "Takahito"


@pytest.mark.parametrize("source", ["compact", "resume"])
def test_compact_or_resume_refire_adds_no_row(source: str) -> None:
    fake = FakeMagickit()
    _push(fake, _start())
    line = _push(fake, _start(source=source))
    assert "status=declared" in line
    assert len(fake.rows) == 1


def test_end_then_start_withdraws_the_end() -> None:
    """D7: a hook end is unverified; the next SessionStart for the UUID clears it."""
    fake = FakeMagickit()
    _push(fake, _start())
    _push(fake, _end(reason="other"))
    row = fake.rows["u-1234567890"]
    assert row["ended_at"] is not None
    assert row["end_reason"] == "other"
    _push(fake, _start(source="resume"))
    assert row["ended_at"] is None


def test_end_sends_the_same_fixed_columns_as_start() -> None:
    fake = FakeMagickit()
    env = {**ENV, "MINDWIRE_IDENTITY": "Takahito"}
    _push(fake, _start(), env)
    line = _push(fake, _end(), env)
    assert "status=declared" in line
    start, end = fake.calls[0][1], fake.calls[1][1]
    for k in ("project", "source", "identity", "embodiment", "host"):
        assert start[k] == end[k]
    assert end["kind"] == "end"
    assert end["end_reason"] == "logout"


def test_clear_ends_the_old_row_and_starts_a_new_one() -> None:
    fake = FakeMagickit()
    _push(fake, _start("old"))
    _push(fake, _end("old", reason="clear"))
    _push(fake, _start("new", source="clear"))
    assert fake.rows["old"]["ended_at"] is not None
    assert fake.rows["new"]["ended_at"] is None


def test_conflict_is_logged_with_field_and_reason() -> None:
    fake = FakeMagickit()
    _push(fake, _start(), {**ENV, "MINDWIRE_IDENTITY": "A"})
    line = _push(fake, _start(), {**ENV, "MINDWIRE_IDENTITY": "B"})
    assert "status=conflict field=identity reason=immutable" in line


def test_project_unset_sends_nothing() -> None:
    fake = FakeMagickit()
    line = _push(fake, _start(), {"MINDWIRE_MAGICKIT_MCP_URL": "http://x"})
    assert "skipped=MINDWIRE_PROJECT-unset" in line
    assert fake.calls == []


def test_non_session_event_sends_nothing() -> None:
    fake = FakeMagickit()
    line = _push(fake, {"hook_event_name": "UserPromptSubmit", "session_id": "u"})
    assert "skipped=not-a-session-event" in line
    assert fake.calls == []


class Boom:
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        raise ConnectionError("down")


class Slow:
    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        await asyncio.sleep(5)


def test_push_failure_exits_zero(tmp_path: Path) -> None:
    """D5: a failing push is one local log line and exit 0, never a stopped session."""
    log = tmp_path / "hook.log"
    env = {**ENV, "MINDWIRE_HOOK_LOG": str(log)}
    rc = sd.main(
        [], stdin=io.StringIO(json.dumps(_start())), environ=env, caller_factory=lambda _u: Boom()
    )
    assert rc == 0
    text = log.read_text(encoding="utf-8")
    assert "failed=raised:ConnectionError" in text
    assert len(text.strip().splitlines()) == 1


def test_url_unset_and_garbage_input_exit_zero(tmp_path: Path) -> None:
    log = tmp_path / "hook.log"
    env = {"MINDWIRE_PROJECT": "p", "MINDWIRE_HOOK_LOG": str(log)}
    assert sd.main([], stdin=io.StringIO(json.dumps(_start())), environ=env) == 0
    assert sd.main([], stdin=io.StringIO("{not json"), environ=env) == 0
    text = log.read_text(encoding="utf-8")
    assert "failed=MINDWIRE_MAGICKIT_MCP_URL-unset" in text
    assert "failed=unreadable-input" in text


def test_slow_push_times_out_and_is_logged() -> None:
    line = asyncio.run(
        sd.push(_start(), ENV, host="h", caller_factory=lambda _u: Slow(), timeout_s=0.05)
    )
    assert "failed=raised:TimeoutError" in line


def test_log_never_carries_the_transcript_path(tmp_path: Path) -> None:
    log = tmp_path / "hook.log"
    env = {**ENV, "MINDWIRE_HOOK_LOG": str(log)}
    fake = FakeMagickit()
    sd.main(
        [], stdin=io.StringIO(json.dumps(_start())), environ=env, caller_factory=lambda _u: fake
    )
    text = log.read_text(encoding="utf-8")
    assert ".jsonl" not in text
    assert "uuid=u-123456 " in text


def test_check_reports_missing_config(capsys: pytest.CaptureFixture[str]) -> None:
    assert sd.main(["--check"], environ={}) == 1
    err = capsys.readouterr().err
    assert "MINDWIRE_MAGICKIT_MCP_URL is not set" in err
    assert "MINDWIRE_PROJECT is not set" in err
    assert sd.main(["--check"], environ=ENV) == 0


def test_check_read_lists_and_never_declares() -> None:
    fake = FakeMagickit()
    assert sd.main(["--check", "--read"], environ=ENV, caller_factory=lambda _u: fake) == 0
    assert [name for name, _ in fake.calls] == ["session_list"]
    assert sd.main(["--check", "--read"], environ=ENV, caller_factory=lambda _u: Boom()) == 1
