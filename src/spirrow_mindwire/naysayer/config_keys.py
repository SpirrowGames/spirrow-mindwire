"""Changed settings keys whose readers the PR gate searches (msg-13974 §A, rule 8 of msg-10565).

T-naysayer-reads-the-repo-read-only, PR 1b-2 (Bohr msg-15959, Einstein msg-15958 / msg-15960).
Rule 8 covers every changed setting, whatever its key length
(tests/test_naysayer_config_keys.py::test_two_character_key_is_searched).

Which keys a changed settings file contributes (Obj-34-1, ``fix_cut``):

- A changed line (added or removed) that is a *simple assignment* -- one key on the line, not a
  YAML list item -- contributes the key(s) on it. A JSON line contributes every ``"k":`` on it.
- Any other changed line (an array element, a continuation, a YAML ``- k: v`` item) has no owner
  this module can name for certain, so the file contributes *every* candidate key found in it:
  the head lines plus its removed lines (``test_yaml_same_depth_list_searches_every_key``).
  No indentation rule is used to guess the owner.
- A file that then still yields no key is reported ``config_key_unresolved``
  (``test_file_with_no_key_is_unresolved``).
- A YAML or TOML file with a multi-line scalar (a YAML ``key: |`` block, a TOML triple-quoted
  string) is always searched whole (``test_multiline_scalar_searches_every_key``).
- A TOML dotted key ``a.b`` (also ``a . b``) is searched as ``a.b`` and as ``b``
  (``test_toml_dotted_key_adds_its_last_part``).
- A JSON key is searched decoded (``test_json_escaped_key_is_decoded``).
"""

from __future__ import annotations

import json
import re
import tomllib
from collections.abc import Iterable

#: Extension -> format. ``.uproject`` / ``.uplugin`` are UE's JSON settings files.
CONFIG_FORMATS = {
    ".ini": "ini",
    ".cfg": "ini",
    ".toml": "toml",
    ".yaml": "yaml",
    ".yml": "yaml",
    ".json": "json",
    ".uproject": "json",
    ".uplugin": "json",
}

_QUOTED = r"\"([^\"]+)\"|'([^']+)'"
#: INI / CFG only: the optional ``+ - . !`` prefix is UE's array-operator syntax (Obj-1-1 of
#: #808 round 1). TOML does not get it: ``-timeout`` is a legal bare TOML key
#: (tests/test_naysayer_config_keys.py::test_toml_leading_hyphen_key_is_kept).
_INI_RE = re.compile(r"^\s*[+\-.!]?(?:" + _QUOTED + r"|([^\s\"'=\[;#][^\s=]*))\s*=")
_TOML_PART = r"\"(?:[^\"\\]|\\.)*\"|'[^']*'|[A-Za-z0-9_\-]+"
_TOML_RE = re.compile(r"^\s*((?:" + _TOML_PART + r")(?:\s*\.\s*(?:" + _TOML_PART + r"))*)\s*=")
#: A plain YAML key may contain spaces (``build target: x``); it ends at the first ``:`` that is
#: followed by a blank (tests/test_naysayer_config_keys.py::test_yaml_plain_key_with_space).
_YAML_RE = re.compile(
    r"^\s*(-\s+)?(?:"
    + _QUOTED
    + r"|([^\s\"'#:{}\[\],-](?:[^:#{}\[\]]*?[^\s:#{}\[\],])?))\s*:(?:\s|$)"
)
#: ``*``, not ``+``: an empty key ``""`` is captured so ``_searchable`` refuses it (#808 round 4,
#: tests/test_naysayer_config_keys.py::test_unsafe_decoded_key_is_unresolved_and_keeps_symbols).
_JSON_RE = re.compile(r"\"((?:[^\"\\]|\\.)*)\"\s*:")
#: Lines that open a multi-line scalar, whose content lines may look like assignments
#: (tests/test_naysayer_config_keys.py::test_multiline_scalar_searches_every_key).
#: Conservative (#808 round 2 Obj-3, ``fix_cut``): any ``|`` / ``>`` indicator that ends a line,
#: so node properties before it (``key: &a |``, ``key: !!str >-``) are covered
#: (tests/test_naysayer_config_keys.py::test_multiline_scalar_with_node_properties).
_YAML_BLOCK_RE = re.compile(r"(?:^|\s)[|>][-+0-9]*\s*(?:#.*)?$")
_TOML_MULTILINE = ('"""', "'''")


def config_format(path: str) -> str | None:
    dot = path.rfind(".")
    return CONFIG_FORMATS.get(path[dot:].lower()) if dot >= 0 else None


def _first(m: re.Match[str], groups: Iterable[int]) -> str | None:
    for g in groups:
        if m.group(g):
            return m.group(g)
    return None


def _json_keys(text: str) -> tuple[list[str], bool]:
    """JSON keys decoded as JSON strings (``"time\\u006fut"`` -> ``timeout``).

    A key that does not decode makes the line not simple, so the whole file is searched
    (tests/test_naysayer_config_keys.py::test_json_escaped_key_is_decoded).
    """
    keys: list[str] = []
    ok = True
    for raw in _JSON_RE.findall(text):
        try:
            keys.append(json.loads('"' + raw + '"'))
        except ValueError:
            ok = False
    return keys, ok and bool(keys)


def _toml_key(group: str) -> list[str] | None:
    """The key's parts decoded with TOML string semantics, via ``tomllib``.

    A basic quoted part has its escapes decoded (``"time\\u006fut"`` -> ``timeout``), a literal
    ``'...'`` part is kept as written. ``None`` when ``tomllib`` rejects the key
    (tests/test_naysayer_config_keys.py::test_toml_escaped_dotted_key_is_decoded).
    """
    try:
        node: object = tomllib.loads(group + " = 0")
    except tomllib.TOMLDecodeError:
        return None
    parts: list[str] = []
    while isinstance(node, dict) and len(node) == 1:
        ((k, node),) = node.items()
        parts.append(k)
    if not parts:
        return None
    if len(parts) > 1:
        return [".".join(parts), parts[-1]]
    return parts


def line_keys(fmt: str, text: str) -> tuple[list[str], bool]:
    """``(keys, simple)``: the keys on one line, and whether the line is a simple assignment."""
    if fmt == "json":
        return _json_keys(text)
    if fmt == "yaml":
        m = _YAML_RE.match(text)
        if not m:
            return [], False
        key = _first(m, (2, 3, 4))
        return ([key] if key else []), m.group(1) is None
    if fmt == "toml":
        t = _TOML_RE.match(text)
        if not t:
            return [], False
        parts = _toml_key(t.group(1))
        return (parts, True) if parts is not None else ([], False)
    m = _INI_RE.match(text)
    if not m:
        return [], False
    key = _first(m, (1, 2, 3))
    if key is None:
        return [], False
    return [key], True


def _has_multiline_scalar(fmt: str, lines: Iterable[str]) -> bool:
    if fmt == "yaml":
        return any(_YAML_BLOCK_RE.search(t) for t in lines)
    if fmt == "toml":
        return any(d in t for t in lines for d in _TOML_MULTILINE)
    return False


def _searchable(key: str) -> bool:
    """Whether ``key`` can be passed to ``git grep -F -e`` as one literal term."""
    if not key or any(c in key for c in "\x00\n\r"):
        return False
    try:
        key.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def file_keys(fmt: str, changed: Iterable[str], whole: Iterable[str]) -> tuple[set[str], bool]:
    """Keys to search for one settings file, and whether any were found.

    ``changed`` is the added and removed line texts; ``whole`` the head lines plus the removed
    lines. ``whole`` is searched for a multi-line scalar opener, and its keys are used when one is
    found or when some changed line is not a simple assignment.

    A key that is not a safe ``git grep`` term makes the whole file unresolved: ``(set(), False)``,
    so no search runs for it. Unsafe is an empty key, an embedded NUL (not a valid argument), a
    newline or carriage return (``git grep`` splits patterns on newlines, even with ``-F``), or a
    string that does not encode as UTF-8, such as an unpaired surrogate from ``\\ud800``
    (tests/test_naysayer_config_keys.py::test_nul_key_is_unresolved_and_keeps_symbols,
    tests/test_naysayer_config_keys.py::test_unsafe_decoded_key_is_unresolved_and_keeps_symbols).
    """
    changed = list(changed)
    whole = list(whole)
    keys: set[str] = set()
    # Obj-1-3 (``fix_cut``): a file with a multi-line scalar is always searched whole, since a
    # changed line inside one only looks like an assignment.
    need_all = _has_multiline_scalar(fmt, [*changed, *whole])
    for text in changed:
        if not text.strip():
            continue
        got, simple = line_keys(fmt, text)
        keys.update(got)
        if not simple:
            need_all = True
    if need_all:
        for text in whole:
            keys.update(line_keys(fmt, text)[0])
    if not all(_searchable(k) for k in keys):
        return set(), False
    return keys, bool(keys)
