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
- A TOML dotted key ``a.b`` is searched as ``a.b`` and as ``b``
  (``test_toml_dotted_key_adds_its_last_part``).
"""

from __future__ import annotations

import re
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
_INI_RE = re.compile(r"^\s*[+\-.!]?(?:" + _QUOTED + r"|([^\s\"'=\[;#][^\s=]*))\s*=")
_YAML_RE = re.compile(
    r"^\s*(-\s+)?(?:" + _QUOTED + r"|([^\s\"'#:{}\[\],-][^\s:#{}\[\],]*))\s*:(?:\s|$)"
)
_JSON_RE = re.compile(r"\"((?:[^\"\\]|\\.)+)\"\s*:")


def config_format(path: str) -> str | None:
    dot = path.rfind(".")
    return CONFIG_FORMATS.get(path[dot:].lower()) if dot >= 0 else None


def _first(m: re.Match[str], groups: Iterable[int]) -> str | None:
    for g in groups:
        if m.group(g):
            return m.group(g)
    return None


def line_keys(fmt: str, text: str) -> tuple[list[str], bool]:
    """``(keys, simple)``: the keys on one line, and whether the line is a simple assignment."""
    if fmt == "json":
        keys = _JSON_RE.findall(text)
        return keys, bool(keys)
    if fmt == "yaml":
        m = _YAML_RE.match(text)
        if not m:
            return [], False
        key = _first(m, (2, 3, 4))
        return ([key] if key else []), m.group(1) is None
    m = _INI_RE.match(text)
    if not m:
        return [], False
    key = _first(m, (1, 2, 3))
    if key is None:
        return [], False
    if fmt == "toml" and "." in key and not (m.group(1) or m.group(2)):
        return [key, key.rsplit(".", 1)[1]], True
    return [key], True


def file_keys(fmt: str, changed: Iterable[str], whole: Iterable[str]) -> tuple[set[str], bool]:
    """Keys to search for one settings file, and whether any were found.

    ``changed`` is the added and removed line texts; ``whole`` the head lines plus the removed
    lines, used only when some changed line is not a simple assignment.
    """
    keys: set[str] = set()
    need_all = False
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
    return keys, bool(keys)
