"""Read-time redaction of the role read-only Magickit tools (ADR-2026-12-06-26).

Every value here is fake: documentation address ranges (192.0.2.0/24, 2001:db8::/32), the
reserved ``.invalid`` / ``.example`` names, and token-shaped strings of placeholder characters.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from spirrow_mindwire.magickit.readonly_redact import (
    MAX_DEPTH,
    MAX_EMBED_LEVELS,
    MAX_JSON_CANDIDATES,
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


# --- PR #661 gate findings ----------------------------------------------------------------------


def test_mcp_text_envelope_with_json_host_is_redacted_structurally() -> None:
    """Finding 1: the enclosing key is ``text``, but the JSON inside it names a host field."""
    envelope = {"content": [{"type": "text", "text": json.dumps({"host": "prodnode"})}]}
    out = redact_result(envelope)
    text = out["content"][0]["text"]
    assert "prodnode" not in text
    assert json.loads(text) == {"host": "<HOST_1>"}


def test_message_body_quoting_a_json_config_is_redacted() -> None:
    body = (
        "Current config:\n```json\n"
        + json.dumps({"service": {"hostname": "nodeone", "repo_path": "srvdir"}, "port": 8000})
        + "\n```\nPlease review.\nNEXT: Einstein"
    )
    out = _text(body)
    assert "nodeone" not in out and "srvdir" not in out
    assert out.startswith("Current config:\n```json\n")
    assert out.endswith("\n```\nPlease review.\nNEXT: Einstein")
    inner = out.split("```json\n", 1)[1].split("\n```", 1)[0]
    assert json.loads(inner) == {
        "service": {"hostname": "<HOST_1>", "repo_path": "<PATH_1>"},
        "port": 8000,
    }


def test_json_in_json_in_a_string_is_redacted_at_every_level() -> None:
    innermost = json.dumps({"address": "plainbox"})
    middle = json.dumps({"payload": innermost})
    out = redact_result({"text": middle})
    assert "plainbox" not in json.dumps(out)
    assert json.loads(json.loads(out["text"])["payload"]) == {"address": "<IP_1>"}


def test_embedded_json_is_always_reserialised_from_the_inspected_value() -> None:
    """Round 2: never the original substring, even when nothing needed redacting."""
    raw = 'see {"a": [1, 2],   "b": "ok"} and [1] here'
    assert _text(raw) == 'see {"a": [1, 2], "b": "ok"} and [1] here'


# --- PR #661 gate round 2: duplicate keys and other decoder round-trip losses ------------------


def test_duplicate_key_hiding_an_earlier_host_fails_closed() -> None:
    with pytest.raises(RedactionError) as info:
        redact_result({"text": '{"host":"prodnode","host":""}'})
    assert "prodnode" not in str(info.value)


def test_duplicate_key_with_a_sensitive_earlier_value_fails_closed() -> None:
    body = 'config: {"api_token": "abcd1234efgh5678", "note": "x", "api_token": "none"} ok'
    with pytest.raises(RedactionError):
        redact_result({"body": body})


def test_nested_duplicate_key_fails_closed() -> None:
    inner = '{"service": {"address": "plainbox", "address": ""}}'
    with pytest.raises(RedactionError):
        redact_result({"text": json.dumps({"payload": inner})})
    with pytest.raises(RedactionError):
        redact_result({"text": '[{"ok": 1}, {"deep": {"host": "a", "host": "b"}}]'})


def test_non_duplicate_embedded_json_still_passes() -> None:
    out = redact_result({"text": '{"host":"prodnode","port":1}'})
    assert json.loads(out["text"]) == {"host": "<HOST_1>", "port": 1}


@pytest.mark.parametrize(
    "embedded",
    [
        '{"n": NaN, "i": Infinity, "host": "plainbox"}',
        '{"big": 123456789012345678901234567890, "f": 1e400, "host": "plainbox"}',
        '{"host": "plain\\u0062ox"}',
        '{"esc": "\\ud800", "host": "plainbox"}',
        '{"host": "plainbox"} trailing 192.0.2.5 data',
        '{"plainbox.example.app": 1, "host": "plainbox"}',
    ],
    ids=["nan-inf", "big-numbers", "unicode-escape", "lone-surrogate", "trailing", "key-name"],
)
def test_decoder_normalisation_cannot_hide_a_value(embedded: str) -> None:
    """Every value the decoder normalises is still walked, and only the walked form is emitted."""
    out = redact_result({"text": f"cfg {embedded} end"})["text"]
    assert "plainbox" not in out
    assert "192.0.2.5" not in out
    # The original spelling is never echoed: an escaped value is emitted only after decoding.
    assert chr(92) + "u0062" not in out


def test_deeply_nested_structure_fails_closed() -> None:
    value: Any = "x"
    for _ in range(200):
        value = {"k": value}
    with pytest.raises(RedactionError):
        redact_result(value)


def test_deeply_embedded_json_fails_closed() -> None:
    value = json.dumps({"host": "plainbox"})
    for _ in range(20):
        value = json.dumps({"text": value})
    with pytest.raises(RedactionError) as info:
        redact_result({"text": value})
    assert "plainbox" not in str(info.value)


def test_json_too_deep_for_the_parser_fails_closed() -> None:
    with pytest.raises(RedactionError):
        redact_result("[" * 100_000 + "]" * 100_000)


@pytest.mark.parametrize(
    "raw",
    ["worker.example.app", "a.b.example.dev", "host.example.py", "box.example.zip:9000"],
)
def test_any_iana_tld_makes_a_hostname(raw: str) -> None:
    """Finding 2: the TLD set is the bundled snapshot, not a hand-picked list."""
    assert _text(f"on {raw} now") == "on <HOST_1> now"


@pytest.mark.parametrize("raw", ["foo.py", "README.md", "run.sh", "main.rs", "src/pkg/x.py"])
def test_plain_file_names_are_kept(raw: str) -> None:
    assert _text(f"edit {raw} now") == f"edit {raw} now"


def test_tld_snapshot_is_bundled_and_complete_enough() -> None:
    from spirrow_mindwire.magickit.readonly_redact import TLDS

    assert {"com", "app", "dev", "py", "md", "zip", "jp", "invalid", "internal"} <= TLDS
    assert len(TLDS) > 1000


# --- carried back from spirrow-magickit#201 (magickit gate msg-3093 Obj-1-7..9) ----------------
# Thread T-readonly-redact-carry-back-magickit-fixes. Test names match #201; the bodies are written
# here from the thread's spec (msg-13094 / msg-13096), not copied from #201.


@pytest.mark.parametrize(
    "raw, hidden",
    [
        ("接続先は192.0.2.10です", "192.0.2.10"),
        ("v6は2001:db8::1です", "2001:db8::1"),
        ("ホストはsvc.example.invalidです", "svc.example.invalid"),
        ("URLはhttps://svc.example.invalid/xを見る", "svc.example.invalid"),
        ("接続はlocalhost:8080です", "localhost"),
        ("場所はC:\\Users\\someone\\repoです", "someone"),
        ("共有は\\\\share\\dir\\fです", "share"),
        ("パスは/home/someone/xです", "someone"),
    ],
)
def test_japanese_adjacent_values_are_redacted(raw: str, hidden: str) -> None:
    """Obj-1-7: Japanese written right against a value no longer prevents a word boundary."""
    out = _text(raw)
    assert hidden not in out
    assert "<" in out


@pytest.mark.parametrize(
    "raw, secret",
    [
        ("設定はpassword=hunter2hunter2です", "hunter2hunter2"),
        ("環境変数MINDWIRE_X_TOKEN=abcd1234efghを使う", "abcd1234efgh"),
        ("ヘッダはBearer " + "d" * 20 + "です", "d" * 20),
    ],
)
def test_japanese_adjacent_secret_assignment_is_redacted(raw: str, secret: str) -> None:
    out = _text(raw)
    assert secret not in out
    assert REDACTED in out


@pytest.mark.parametrize("raw", ["service.zip:8443", "service.py:8443", "notes.md:443"])
def test_filename_exemption_refused_with_port(raw: str) -> None:
    """Obj-1-8: a lone ``name.ext:NNN`` is a host and a port, not a file name."""
    assert _text(f"on {raw} now") == "on <HOST_1> now"


@pytest.mark.parametrize(
    "raw",
    ["edit src/x.py:12 now", "edit src\\x.py:12 now", "edit src/x.py:3 now", "see a/b.md:120"],
)
def test_line_reference_in_a_path_is_kept(raw: str) -> None:
    assert _text(raw) == raw


@pytest.mark.parametrize("raw", ["server.py:232", "x.py:3", "service.zip:8"])
def test_bare_filename_line_reference_is_hidden(raw: str) -> None:
    """Accepted cost (msg-13056 DECIDED): with no directory in front, a line reference is hidden.
    One digit is a port too (PR #733 gate round 1, Obj-1): ``service.zip:8`` is an endpoint."""
    assert _text(f"see {raw} now") == "see <HOST_1> now"


def test_overlong_port_refuses_the_exemption() -> None:
    """PR #733 gate round 1, Obj-1: a ``:`` + digit the match did not take is still a port."""
    out = _text("on service.zip:123456 now")
    assert "service.zip" not in out


@pytest.mark.parametrize(
    "raw",
    [
        "//service.zip:8443/private",
        "see //service.zip:8443/private",
        "\\\\service.zip:8443",
        "//service.zip/private",
        "see //service.zip/private",
        "//service.zip",
    ],
)
def test_protocol_relative_authority_is_hidden(raw: str) -> None:
    """PR #733 gate round 1, Obj-2 / round 2, Obj-1: one slash is a path element, two are an
    authority, whether or not a port follows."""
    assert "service.zip" not in _text(raw)


@pytest.mark.parametrize("letter", ["\u0130", "\u0131", "\u017f", "\u212a"])
def test_ignorecase_extra_letters_after_tld_do_not_block(letter: str) -> None:
    """PR #733 gate round 1, Obj-3: the hostname labels are ASCII-scoped, so a case-folding
    letter right after the TLD is not swallowed into it (``invalid\u212a`` is not a TLD)."""
    out = _text(f"svc.example.invalid{letter} and svc.example.com{letter}")
    assert "svc.example" not in out


def test_filename_with_port_at_string_start_is_not_after_a_separator() -> None:
    """Obj-1-2: at index 0, ``string[-1]`` is the END of the string, here a ``/``."""
    assert _text("service.zip:8443/") == "<HOST_1>/"


@pytest.mark.parametrize(
    "raw, expected",
    [
        ("/internal.example.com:8443", "/<HOST_1>"),
        ("/box.example.zip:8443", "/<HOST_1>"),
    ],
)
def test_dotted_host_with_port_after_a_slash_is_hidden(raw: str, expected: str) -> None:
    """Obj-1-3: after a separator only a one-dot ``name.ext`` is kept; a host is still a host."""
    assert _text(raw) == expected


def test_embedded_json_in_dict_key_is_walked() -> None:
    """Obj-1-9: a key holding JSON gets the same structural walk as a value."""
    key = json.dumps({"host": "plainbox"})
    out = redact_result({key: 1})
    assert len(out) == 1
    (new_key,) = out
    assert "plainbox" not in new_key
    assert json.loads(new_key) == {"host": "<HOST_1>"}
    assert out[new_key] == 1


def _embedded(levels: int) -> str:
    """A string that holds JSON ``levels`` times over (``"[\"[\\\"x\\\"]\"]"`` ...)."""
    s = "x"
    for _ in range(levels):
        s = json.dumps([s])
    return s


def test_embedded_key_inherits_the_embed_budget() -> None:
    """PR #733 gate round 1, Obj-4: a key's embedded JSON counts against the levels already used.
    At the top a key may hold MAX_EMBED_LEVELS levels; one level down it may hold one fewer."""
    top = _embedded(MAX_EMBED_LEVELS)
    redact_result({top: 1})
    with pytest.raises(RedactionError):
        redact_result({"text": json.dumps({top: 1})})
    redact_result({"text": json.dumps({_embedded(MAX_EMBED_LEVELS - 1): 1})})
    with pytest.raises(RedactionError):
        redact_result({_embedded(MAX_EMBED_LEVELS + 1): 1})


def _nest(levels: int, leaf: Any) -> Any:
    out = leaf
    for _ in range(levels):
        out = {"a": out}
    return out


def test_embedded_key_inherits_the_depth_budget() -> None:
    """PR #733 gate round 1, Obj-4 / round 2, Obj-3: a key's embedded JSON counts against the
    depth already used. The boundary is computed from the depth accounting, not searched for:
    ``_nest(n, {key: 1})`` walks the ``{key: 1}`` dict at depth ``n``; the key's three lists sit
    at ``n + 1 .. n + 3`` and the ``"x"`` inside them at ``n + 4``, which may not exceed
    MAX_DEPTH."""
    key = json.dumps([[["x"]]])
    ok = MAX_DEPTH - 4
    redact_result(_nest(ok, {key: 1}))
    with pytest.raises(RedactionError):
        redact_result(_nest(ok + 1, {key: 1}))
    redact_result(_nest(ok + 1, {"x": 1}))  # without the embedded key the same depth is fine


def test_embedded_key_spends_the_candidate_budget() -> None:
    """PR #733 gate round 1, Obj-4: ``{`` positions in a key count against MAX_JSON_CANDIDATES."""
    redact_result({"{" * MAX_JSON_CANDIDATES: 1})
    with pytest.raises(RedactionError):
        redact_result({"{" * (MAX_JSON_CANDIDATES + 1): 1})


def test_candidate_budget_is_per_string_for_keys_as_for_values() -> None:
    """PR #733 gate round 2, Obj-2: MAX_JSON_CANDIDATES bounds ONE string (its docstring), for a
    value and for a key alike, so a key is charged exactly as a value is. Two strings each at the
    limit pass, as key or value; one more ``{`` in either fails closed."""
    full = "{" * MAX_JSON_CANDIDATES
    redact_result({"a": full, "b": full})
    redact_result({full: 1, full + " ": 2})
    with pytest.raises(RedactionError):
        redact_result({"a": full, "b": full + "{"})
    with pytest.raises(RedactionError):
        redact_result({full: 1, full + "{": 2})


def test_embedded_json_keys_that_collapse_still_fail_closed() -> None:
    keys = [json.dumps({"api_token": "abcd1111"}), json.dumps({"api_token": "abcd2222"})]
    with pytest.raises(RedactionError) as info:
        redact_result({keys[0]: 1, keys[1]: 2})
    assert "abcd1111" not in str(info.value) and "abcd2222" not in str(info.value)


@pytest.mark.parametrize(
    "raw, hidden",
    [
        ("利用者@example.com", "利用者"),
        ("山田user@example.com です", "山田"),
        ("山田user@example.com です", "user"),
    ],
)
def test_unicode_local_part_email_is_redacted(raw: str, hidden: str) -> None:
    """Obj-1-1 (thread round 1): only the boundaries are ASCII; a non-ASCII local part is hidden."""
    out = _text(raw)
    assert hidden not in out
    assert "<EMAIL_1>" in out


def test_japanese_adjacent_email_is_redacted() -> None:
    out = _text("連絡はuser@example.comまで")
    assert "user" not in out and "example.com" not in out
    assert out.endswith("<EMAIL_1>まで")


@pytest.mark.parametrize(
    "raw",
    [
        "ip \uff11\uff19\uff12.\uff10.\uff12.\uff11\uff10 here",
        "接続先は\uff11\uff19\uff12.\uff10.\uff12.\uff11\uff10です",
    ],
)
def test_fullwidth_digit_ipv4_behaviour_is_unchanged(raw: str) -> None:
    """Pins the pre-change behaviour (measured on develop d3db581f, 2026-12-22): ``\\d`` stays
    Unicode so full-width digits are still candidates, and :mod:`ipaddress` refuses them, so the
    text is returned as it was. This change neither widens nor narrows that."""
    assert _text(raw) == raw


@pytest.mark.parametrize(
    "raw, hidden",
    [
        ("\u212ahttps://example.com/private", "private"),
        ("\u017f192.0.2.10", "192.0.2.10"),
        ("\u0131api_key=abcd1234", "abcd1234"),
        ("\u017fC:\\Users\\someone\\x", "someone"),
        ("\u212aC:\\Users\\someone\\x", "someone"),
    ],
)
def test_ignorecase_extra_letters_do_not_block_boundary(raw: str, hidden: str) -> None:
    """Obj-2-1: under ``(?i)`` a hand-written ``[A-Za-z]`` also matches U+212A KELVIN SIGN,
    U+017F, U+0131 and U+0130; the boundaries use scoped ``(?a:...)`` so these letters are not
    word characters there. The inputs are escapes so the Kelvin sign cannot be mistaken for K."""
    assert hidden not in _text(raw)
