r"""The public ``eval/`` tree carries no chat bodies and no unredacted infra values.

Spec: T-public-eval-data-drops-chat-bodies — Fermi msg-15041 (decided item 4: stop re-entry with
one small CI test), Bohr design v2 msg-15075 §4, Einstein go msg-15076, Takahito ruling relayed
in the 2027-01-01 human message (the body-key check fails only on a str / list / object value,
so ``harvest.json``'s integer ``by_eval_set.body`` count passes).

(a) every tracked ``.json`` / ``.jsonl`` under ``eval/`` is walked as JSON; a body-carrying key
    (``BODY_KEYS``) whose value is a string, list or object fails the test.
(b) every tracked file under ``eval/`` is read as UTF-8 text (a file that does not decode fails
    rather than being skipped, msg-15076 advisory 1) and searched with the IPv4 and Windows
    profile rules of ``scripts/tierc_casebook.py`` (reused, not copied) plus an e-mail rule. A
    profile name written as a ``<...>`` placeholder is the only exclusion.

A failure names the file, the line and the kind only, through ``pytest.fail(pytrace=False)``, so
the matched value is never printed into CI logs (C-42).
"""

from __future__ import annotations

import importlib.util
import json
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parent.parent


def _load(name: str) -> Any:
    spec = importlib.util.spec_from_file_location(f"{name}_module", ROOT / "scripts" / f"{name}.py")
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[f"{name}_module"] = mod
    spec.loader.exec_module(mod)
    return mod


casebook = _load("tierc_casebook")

BODY_KEYS = frozenset(
    {"head_summary", "body_head", "body", "prior", "following", "recent_events", "jev_input"}
)
# Local part, then a dotted domain; the classes are simple so a long line stays cheap to scan.
_EMAIL = re.compile(r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_PLACEHOLDER = re.compile(r"<[^<>]*>")


def body_key_hits(value: Any, path: str = "$") -> Iterator[str]:
    """Yield the JSON path of every body key holding a str / list / object value."""
    if isinstance(value, dict):
        for key, child in value.items():
            here = f"{path}.{key}"
            if key in BODY_KEYS and isinstance(child, (str, list, dict)):
                yield here
            yield from body_key_hits(child, here)
    elif isinstance(value, list):
        for i, child in enumerate(value):
            yield from body_key_hits(child, f"{path}[{i}]")


def infra_hits(line: str) -> Iterator[str]:
    """Yield the kind of every unredacted infra value in one line of raw text."""
    if casebook._IPV4.search(line):
        yield "ipv4"
    for m in casebook._WIN_PROFILE.finditer(line):
        name = m.group(0)[len(m.group(1)) :]
        if not _PLACEHOLDER.fullmatch(name):
            yield "windows-profile-path"
            break
    if _EMAIL.search(line):
        yield "email"


def _tracked_eval_files() -> list[Path]:
    out = subprocess.run(
        ["git", "ls-files", "-z", "--", "eval"],
        cwd=ROOT,
        capture_output=True,
        check=True,
    ).stdout.decode("utf-8")
    return [ROOT / name for name in out.split("\0") if name]


def test_tracked_eval_json_carries_no_chat_body_keys() -> None:
    problems: list[str] = []
    for path in _tracked_eval_files():
        rel = path.relative_to(ROOT).as_posix()
        if path.suffix == ".jsonl":
            with path.open(encoding="utf-8") as fh:
                for lineno, line in enumerate(fh, start=1):
                    if line.strip():
                        for hit in body_key_hits(json.loads(line)):
                            problems.append(f"{rel}:{lineno}: chat-body key {hit}")
        elif path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            for hit in body_key_hits(data):
                problems.append(f"{rel}: chat-body key {hit}")
    if problems:
        pytest.fail("\n".join(problems), pytrace=False)


def test_tracked_eval_text_carries_no_infra_values() -> None:
    problems: list[str] = []
    for path in _tracked_eval_files():
        rel = path.relative_to(ROOT).as_posix()
        try:
            text = path.read_bytes().decode("utf-8")
        except UnicodeDecodeError:
            problems.append(f"{rel}: not UTF-8, cannot be checked")
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for kind in infra_hits(line):
                problems.append(f"{rel}:{lineno}: {kind}")
    if problems:
        pytest.fail("\n".join(problems), pytrace=False)


# --- the rules themselves, on synthetic input (no real value appears in this file) -------------


@pytest.mark.parametrize(
    ("line", "kind"),
    [
        (r"log at C:\Users\someone\work", "windows-profile-path"),
        (r'{"p": "C:\\Users\\someone\\work"}', "windows-profile-path"),
        ("C:/Users/someone/work", "windows-profile-path"),
        ("route=192.0.2.10:8110", "ipv4"),
        ("mail someone.else+x@example.invalid now", "email"),
    ],
)
def test_rules_find_synthetic_values(line: str, kind: str) -> None:
    assert kind in set(infra_hits(line))


@pytest.mark.parametrize(
    "line",
    [
        r"the rule rewrites C:\Users\<name> to a placeholder",
        r'{"rule": "C:\\Users\\<user>\\x"}',
        "C:/Users/<name>",
        "version 1.2.3 and route=<ipv4>:8110",
    ],
)
def test_rules_pass_placeholders(line: str) -> None:
    assert list(infra_hits(line)) == []


def test_body_key_rule_fails_on_text_and_passes_a_count() -> None:
    assert list(body_key_hits({"by_eval_set": {"body": 209}})) == []
    assert list(body_key_hits({"row": {"body": "text"}})) == ["$.row.body"]
    assert list(body_key_hits([{"prior": []}, {"jev_input": {}}])) == [
        "$[0].prior",
        "$[1].jev_input",
    ]
