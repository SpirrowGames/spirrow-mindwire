"""Read-time redaction of the role read-only Magickit tools (ADR-2026-12-06-26).

Every value here is fake: documentation address ranges (192.0.2.0/24, 2001:db8::/32), the
reserved ``.invalid`` / ``.example`` names, and token-shaped strings of placeholder characters.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from spirrow_mindwire.magickit.readonly_redact import (
    REDACTED,
    RedactionError,
    redact_result,
)


def _text(value: str) -> str:
    out = redact_result(value)
    assert isinstance(out, str)
    return out


def test_url_with_host_becomes_one_endpoint_placeholder() -> None:
    assert _text("see http://192.0.2.10:8000/v1/x for it.") == "see <ENDPOINT_1> for it."
    assert _text("https://svc.example.invalid/health") == "<ENDPOINT_1>"


def test_chatroom_locator_is_not_an_endpoint() -> None:
    assert _text("chatroom://spirrow-mindwire/T-x") == "chatroom://spirrow-mindwire/T-x"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("ip 192.0.2.10 here", "ip <IP_1> here"),
        ("end of sentence 192.0.2.10.", "end of sentence <IP_1>."),
        ("net 192.0.2.0/24", "net <IP_1>"),
        ("v6 2001:db8::1 here", "v6 <IP_1> here"),
        ("loop ::1 here", "loop <IP_1> here"),
    ],
)
def test_addresses_are_replaced(raw: str, expected: str) -> None:
    assert _text(raw) == expected


@pytest.mark.parametrize(
    "raw",
    [
        "at 12:34:56 local",
        "2026-12-06T12:34:56Z",
        "std::string and a::b::c",
        "version 1.2.3.400",
        "commit 0123456789abcdef0123456789abcdef01234567",
        "msg-5296 / T-agent-context-redaction-and-post-chokepoint",
        "edit src/spirrow_mindwire/conductor/handoff.py:2075",
        "read .claude/settings.local.json and install.sh",
        "GET /v1/projects/p/threads",
        "TIER-C-CHECK: none\nNEXT: Heisenberg",
    ],
)
def test_ordinary_spec_text_is_untouched(raw: str) -> None:
    assert _text(raw) == raw


def test_hostnames_and_localhost() -> None:
    assert _text("on svc.example.invalid and localhost:8080") == "on <HOST_1> and <HOST_2>"
    assert _text("box.corp.internal:9000 ok") == "<HOST_1> ok"


def test_host_identifying_paths() -> None:
    out = _text(r"in C:\Users\someone\repo and /home/someone/x and ~/y and \\share\dir\f")
    # Numbered in the order the rules run (drive, UNC, POSIX), not left to right.
    assert out == "in <PATH_1> and <PATH_3> and <PATH_4> and <PATH_2>"


def test_email_is_replaced() -> None:
    assert _text("mail a.b@example.invalid now") == "mail <EMAIL_1> now"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("tok ghp_" + "A" * 36 + " end", f"tok {REDACTED} end"),
        ("tok github_pat_" + "B" * 30, f"tok {REDACTED}"),
        ("key sk-ant-" + "c" * 30, f"key {REDACTED}"),
        ("Authorization: Bearer " + "d" * 20, f"Authorization: Bearer {REDACTED}"),
        ("MINDWIRE_X_TOKEN=abcd1234efgh", f"MINDWIRE_X_TOKEN={REDACTED}"),
        ('"password": "hunter2hunter2"', f'"password": "{REDACTED}"'),
        (
            "-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY----- after",
            f"{REDACTED} after",
        ),
        ("-----BEGIN RSA PRIVATE KEY-----\nAAAA unterminated", REDACTED),
    ],
)
def test_secrets_are_redacted(raw: str, expected: str) -> None:
    assert _text(raw) == expected


def test_placeholders_are_stable_within_one_call_and_restart_across_calls() -> None:
    payload = {"a": "192.0.2.1 then 192.0.2.2", "b": ["192.0.2.1"]}
    assert redact_result(payload) == {"a": "<IP_1> then <IP_2>", "b": ["<IP_1>"]}
    assert redact_result({"c": "192.0.2.2"}) == {"c": "<IP_1>"}


def test_key_rules_replace_single_label_values_whole() -> None:
    """A single-label host in a structured field is caught by its key, not by a text pattern."""
    payload = {
        "targets": [
            {
                "name": "svc",
                "repo_path": "/srv/app",
                "health_url": "http://h:1/health",
                "host": "plainhost",
                "address": "plainhost",
                "api_token": "x",
                "services": ["svc-a"],
                "has_backup": True,
            }
        ],
        "ref": "origin/main",
    }
    assert redact_result(payload) == {
        "targets": [
            {
                "name": "svc",
                "repo_path": "<PATH_1>",
                "health_url": "<ENDPOINT_1>",
                "host": "<HOST_1>",
                "address": "<IP_1>",
                "api_token": REDACTED,
                "services": ["svc-a"],
                "has_backup": True,
            }
        ],
        "ref": "origin/main",
    }


def test_chatroom_thread_stays_readable_with_infra_values_replaced() -> None:
    thread: dict[str, Any] = {
        "thread": {
            "project": "spirrow-mindwire",
            "thread_id": "T-x",
            "title": "spec",
            "owner": "Bohr",
            "status": "active",
            "tags": ["design"],
            "chatroom_uri": "chatroom://spirrow-mindwire/T-x",
            "msg_count": 2,
        },
        "messages": [
            {
                "msg_id": "msg-1",
                "author": "Bohr",
                "created_at": "2026-12-06T01:02:03Z",
                "tags": ["spec"],
                "body": "Call http://svc.example.invalid:8000/mcp from 192.0.2.7, then edit "
                "src/x.py:12.\nNEXT: Einstein",
            }
        ],
        "mode": "full",
    }
    out = redact_result(thread)
    msg = out["messages"][0]
    assert msg["body"] == "Call <ENDPOINT_1> from <IP_1>, then edit src/x.py:12.\nNEXT: Einstein"
    assert {k: v for k, v in msg.items() if k != "body"} == {
        k: v for k, v in thread["messages"][0].items() if k != "body"
    }
    assert out["thread"] == thread["thread"]


def test_dict_keys_are_redacted_too() -> None:
    assert redact_result({"192.0.2.9": 1}) == {"<IP_1>": 1}


@pytest.mark.parametrize("value", [object(), {"a": {1, 2}}, [b"bytes"], {1: "int key"}])
def test_non_json_fails_closed(value: Any) -> None:
    with pytest.raises(RedactionError):
        redact_result(value)


def test_error_messages_carry_no_raw_value() -> None:
    with pytest.raises(RedactionError) as info:
        redact_result({"a": {"192.0.2.55"}})
    assert "192.0.2.55" not in str(info.value)


def test_unexpected_failure_inside_the_walk_fails_closed() -> None:
    class _Boom:
        def walk(self, value: Any) -> Any:
            raise KeyError("192.0.2.66")

    with pytest.raises(RedactionError) as info:
        redact_result({"a": "b"}, redactor_factory=_Boom)  # type: ignore[arg-type]
    assert "192.0.2.66" not in str(info.value)


def test_result_is_json_serialisable() -> None:
    json.dumps(redact_result({"a": [1, 2.5, None, True, "192.0.2.1"]}))
