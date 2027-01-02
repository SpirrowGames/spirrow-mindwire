"""PR 1b-2: readers of changed settings keys (Bohr msg-15959, Einstein msg-15958 / round 34)."""

from __future__ import annotations

import itertools
import subprocess
from collections.abc import Sequence
from pathlib import Path

import pytest
from test_naysayer_gather_select import Repo, _git

from spirrow_mindwire.naysayer import attach as at
from spirrow_mindwire.naysayer import config_keys as ck
from spirrow_mindwire.naysayer import gather_select as gs
from spirrow_mindwire.naysayer.repo_read import RepoReader, RepoSource, git_runner


def _run(
    tmp_path: Path,
    before: dict[str, str | None],
    after: dict[str, str | None],
    **kw: object,
) -> tuple[list[at.SpanRequest], list[at.NotAttached]]:
    tmp_path.mkdir(parents=True, exist_ok=True)
    repo = Repo(tmp_path / "r")
    base = repo.commit(before)
    head = repo.commit(after)
    diff = _git(repo.root, "diff", base, head)
    git_dir = repo.root / ".git"
    reader = RepoReader([RepoSource("head", git_dir, head)])
    notes: list[at.NotAttached] = []
    reqs = gs.select_spans(
        diff,
        sha=head,
        read_lines=lambda p: reader.pinned_lines("head", p),
        run=kw.pop("run", None) or git_runner(git_dir),  # type: ignore[arg-type]
        eligible=lambda _p: True,
        not_attached=notes,
        **kw,  # type: ignore[arg-type]
    )
    return reqs, notes


def _config_paths(reqs: Sequence[at.SpanRequest]) -> set[str]:
    return {r.path for r in reqs if r.note == "kind=config_key"}


def _keys(fmt: str, line: str) -> list[str]:
    return ck.line_keys(fmt, line)[0]


def test_key_extraction_per_format() -> None:
    assert _keys("ini", "+Paths=../Content") == ["Paths"]  # UE array syntax
    assert _keys("ini", "[/Script/Engine.Engine]") == []  # section header, not a key
    assert _keys("ini", "; Key=1") == []
    assert _keys("toml", '"build target" = "x"') == ["build target"]
    assert _keys("toml", "'timeout' = 3") == ["timeout"]  # quotes are not part of the term
    assert _keys("yaml", "  allowed_roles:") == ["allowed_roles"]
    assert _keys("yaml", '"build target": x') == ["build target"]
    assert _keys("json", '{"id": 1, "name": "x"}') == ["id", "name"]  # every key on the line
    assert ck.config_format("Game.uproject") == "json"
    assert ck.config_format("P.uplugin") == "json"
    assert ck.config_format("m.py") is None


def test_toml_dotted_key_adds_its_last_part(tmp_path: Path) -> None:
    reqs, _ = _run(
        tmp_path,
        {"c.toml": "server.timeout = 30\n", "r.py": "x = 1\n" * 30 + 'c["timeout"]\n'},
        {"c.toml": "server.timeout = 40\n"},
    )
    assert ck.line_keys("toml", "server.timeout = 1")[0] == ["server.timeout", "timeout"]
    assert "r.py" in _config_paths(reqs)


def test_two_character_key_is_searched(tmp_path: Path) -> None:
    # Obj-33-1: no length cut; rule 8 covers every changed setting.
    reqs, _ = _run(
        tmp_path,
        {"c.json": '{"id": 1}\n', "r.py": 'v = cfg["id"]\n'},
        {"c.json": '{"id": 2}\n'},
    )
    assert "r.py" in _config_paths(reqs)


def test_removed_key_readers_are_attached(tmp_path: Path) -> None:
    reqs, _ = _run(
        tmp_path,
        {"c.ini": "[s]\nlegacy_flag=1\nother=2\n", "r.py": 'cfg.get("legacy_flag")\n'},
        {"c.ini": "[s]\nother=2\n"},
    )
    assert "r.py" in _config_paths(reqs)


YAML_SAME_DEPTH = "permissions:\n  allowed_roles:\n  - reviewer\n  - proposer\n"


def test_yaml_same_depth_list_searches_every_key(tmp_path: Path) -> None:
    # Obj-34-1: the list item is at the owner's depth; no owner is guessed, every key is searched.
    reqs, notes = _run(
        tmp_path,
        {"c.yaml": YAML_SAME_DEPTH, "r.py": 'roles = conf["allowed_roles"]\n'},
        {"c.yaml": YAML_SAME_DEPTH.replace("proposer", "implementer")},
    )
    assert "r.py" in _config_paths(reqs)
    assert notes == []


def test_unindented_toml_array_searches_every_key(tmp_path: Path) -> None:
    src = 'allowed_roles = [\n"reviewer",\n"proposer",\n]\n'
    reqs, _ = _run(
        tmp_path,
        {"c.toml": src, "r.py": 'conf["allowed_roles"]\n'},
        {"c.toml": src.replace("proposer", "implementer")},
    )
    assert "r.py" in _config_paths(reqs)


def test_json_array_element_searches_every_key(tmp_path: Path) -> None:
    src = '{\n  "allowed_roles": [\n    "reviewer",\n    "proposer"\n  ]\n}\n'
    reqs, _ = _run(
        tmp_path,
        {"c.json": src, "r.py": 'conf["allowed_roles"]\n'},
        {"c.json": src.replace("proposer", "implementer")},
    )
    assert "r.py" in _config_paths(reqs)


def test_file_with_no_key_is_unresolved(tmp_path: Path) -> None:
    reqs, notes = _run(tmp_path, {"c.json": "[1, 2]\n"}, {"c.json": "[1, 3]\n"})
    assert _config_paths(reqs) == set()
    assert notes == [at.NotAttached("head:c.json", "config_key_unresolved")]


SYMBOL_BEFORE: dict[str, str | None] = {
    "m.py": "def f():\n    return 1\n",
    "u.py": "f()\n",
    "c.json": '{"timeout": 1}\n',
    "r.py": "x = 0\n" * 30 + 'cfg["timeout"]\n',
}


def test_config_search_leaves_symbol_attachments_unchanged(tmp_path: Path) -> None:
    # Advisory 34-3: the same diff, config search on vs. off (no config keys), same symbols.
    after: dict[str, str | None] = {
        "m.py": "def f():\n    return 2\n",
        "c.json": '{"timeout": 2}\n',
    }
    reqs, _ = _run(tmp_path / "a", SYMBOL_BEFORE, after)
    callers = [r for r in reqs if r.priority is at.Priority.CALLER and not r.note]
    config = [r for r in reqs if r.note == "kind=config_key"]
    assert {r.path for r in callers} == {"u.py"}
    assert {r.path for r in config} == {"r.py"}
    # Config readers come after every symbol caller, so the fit drops them first.
    assert reqs.index(config[0]) > max(reqs.index(r) for r in callers)
    before_off: dict[str, str | None] = {**SYMBOL_BEFORE, "c.json": "[1]\n"}
    after_off: dict[str, str | None] = {**after, "c.json": "[2]\n"}
    off, _ = _run(tmp_path / "b", before_off, after_off)
    assert [r for r in off if r.priority is at.Priority.CALLER and not r.note] == callers


def test_config_budget_exhaustion_keeps_symbol_spans(tmp_path: Path) -> None:
    # Advisory 34-3: the deadline passes during the config stage; symbols survive.
    after: dict[str, str | None] = {
        "m.py": "def f():\n    return 2\n",
        "c.json": '{"timeout": 2}\n',
    }
    greps: list[str] = []
    real: list[object] = []

    def run(args: Sequence[str], **kw: object) -> subprocess.CompletedProcess[bytes]:
        greps.append(args[6])
        return real[0](args, **kw)  # type: ignore[operator, no-any-return]

    repo = Repo(tmp_path / "r")
    base = repo.commit(SYMBOL_BEFORE)
    head = repo.commit(after)
    diff = _git(repo.root, "diff", base, head)
    git_dir = repo.root / ".git"
    real.append(git_runner(git_dir))
    reader = RepoReader([RepoSource("head", git_dir, head)])
    # In time through the symbol stage, past the budget from the config grep on.
    ticks = itertools.chain([0.0] * 6, itertools.repeat(10.0)).__next__
    notes: list[at.NotAttached] = []
    reqs = gs.select_spans(
        diff,
        sha=head,
        read_lines=lambda p: reader.pinned_lines("head", p),
        run=run,
        eligible=lambda _p: True,
        max_seconds=5.0,
        clock=ticks,
        not_attached=notes,
    )
    assert "f" in greps
    assert {r.path for r in reqs if r.priority is at.Priority.CALLER} == {"u.py"}
    assert _config_paths(reqs) == set()
    assert notes == [at.NotAttached("head:config keys", "config_search_budget")]


def test_toml_leading_hyphen_key_is_kept(tmp_path: Path) -> None:
    # #808 round 1 Obj-1: the UE operator prefix is INI-only; "-timeout" is a bare TOML key.
    assert _keys("toml", "-timeout = 30") == ["-timeout"]
    assert _keys("ini", "-Paths=x") == ["Paths"]
    reqs, _ = _run(
        tmp_path,
        {"c.toml": "-timeout = 30\n", "r.py": 'v = cfg["-timeout"]\n'},
        {"c.toml": "-timeout = 40\n"},
    )
    assert "r.py" in _config_paths(reqs)


def test_json_escaped_key_is_decoded(tmp_path: Path) -> None:
    # #808 round 1 Obj-2: the key is searched as the decoded string, not its serialized form.
    reqs, _ = _run(
        tmp_path,
        {"c.json": '{"time\\u006fut": 30}\n', "r.py": 'v = cfg["timeout"]\n'},
        {"c.json": '{"time\\u006fut": 40}\n'},
    )
    assert "r.py" in _config_paths(reqs)
    # A key that does not decode is not simple, so the whole file is searched.
    assert ck.line_keys("json", '"bad\\x": 1') == ([], False)


def test_multiline_scalar_searches_every_key(tmp_path: Path) -> None:
    # #808 round 1 Obj-3: assignment-shaped content of a multi-line scalar also searches its owner.
    reqs, _ = _run(
        tmp_path / "y",
        {"c.yaml": "message: |\n  status: pending\n", "r.py": 'v = cfg["message"]\n'},
        {"c.yaml": "message: |\n  status: complete\n"},
    )
    assert "r.py" in _config_paths(reqs)
    reqs, _ = _run(
        tmp_path / "t",
        {"c.toml": 'message = """\nstatus = 1\n"""\n', "r.py": 'v = cfg["message"]\n'},
        {"c.toml": 'message = """\nstatus = 2\n"""\n'},
    )
    assert "r.py" in _config_paths(reqs)


def test_yaml_plain_key_with_space(tmp_path: Path) -> None:
    # #808 round 1 Obj-4: an unrelated recognised key ("enabled") must not hide the changed one.
    assert _keys("yaml", "build target: production") == ["build target"]
    reqs, notes = _run(
        tmp_path / "y",
        {
            "c.yaml": "enabled: true\nbuild target: development\n",
            "r.py": 'v = cfg["build target"]\n',
        },
        {"c.yaml": "enabled: true\nbuild target: production\n"},
    )
    assert "r.py" in _config_paths(reqs)
    assert not [n for n in notes if n.reason == "config_key_unresolved"]


def test_toml_dotted_key_with_spaces_around_dots(tmp_path: Path) -> None:
    # #808 round 1 Obj-4: whitespace around a dotted-key separator is legal TOML.
    assert _keys("toml", "server . timeout = 30") == ["server.timeout", "timeout"]
    reqs, _ = _run(
        tmp_path,
        {"c.toml": "enabled = true\nserver . timeout = 30\n", "r.py": 'c["timeout"]\n'},
        {"c.toml": "enabled = true\nserver . timeout = 40\n"},
    )
    assert "r.py" in _config_paths(reqs)


def test_changed_text_is_kept_for_settings_files_only() -> None:
    # #808 round 1 advisory 6: source-code diffs keep no added / removed text.
    diff = (
        "diff --git a/m.py b/m.py\n--- a/m.py\n+++ b/m.py\n@@ -1 +1 @@\n-a = 1\n+a = 2\n"
        "diff --git a/c.ini b/c.ini\n--- a/c.ini\n+++ b/c.ini\n@@ -1 +1 @@\n-k=1\n+k=2\n"
    )
    by_path = {fc.path: fc for fc in gs.parse_changes(diff)}
    assert by_path["m.py"].added_text == [] and by_path["m.py"].removed_text == []
    assert by_path["c.ini"].added_text == ["k=2"] and by_path["c.ini"].removed_text == ["k=1"]


def test_nul_key_is_unresolved_and_keeps_symbols(tmp_path: Path) -> None:
    # #808 round 2 Obj-1: a decoded key with an embedded NUL cannot be a git argument; the file is
    # reported unresolved, nothing raises, and the symbol callers are still attached.
    after: dict[str, str | None] = {
        "m.py": "def f():\n    return 2\n",
        "c.json": '{"a\\u0000b": 2}\n',
    }
    before: dict[str, str | None] = {**SYMBOL_BEFORE, "c.json": '{"a\\u0000b": 1}\n'}
    reqs, notes = _run(tmp_path, before, after)
    assert {r.path for r in reqs if r.priority is at.Priority.CALLER and not r.note} == {"u.py"}
    assert not _config_paths(reqs)
    assert [n.reason for n in notes if n.what.endswith("c.json")] == ["config_key_unresolved"]


def test_toml_escaped_dotted_key_is_decoded(tmp_path: Path) -> None:
    # #808 round 2 Obj-2: basic quoted parts are decoded, literal parts kept as written.
    assert _keys("toml", 'server . "time\\u006fut" = 30') == ["server.timeout", "timeout"]
    assert _keys("toml", "'a\\b' = 1") == ["a\\b"]
    reqs, _ = _run(
        tmp_path,
        {"c.toml": 'server . "time\\u006fut" = 30\n', "r.py": 'c["server"]["timeout"]\n'},
        {"c.toml": 'server . "time\\u006fut" = 40\n'},
    )
    assert "r.py" in _config_paths(reqs)


def test_multiline_scalar_with_node_properties(tmp_path: Path) -> None:
    # #808 round 2 Obj-3: an anchor or tag before the block indicator still forces a whole search.
    for i, opener in enumerate(["message: &msg |", "message: !!str >-  # note"]):
        reqs, _ = _run(
            tmp_path / str(i),
            {"c.yaml": f"{opener}\n  status: pending\n", "r.py": 'v = cfg["message"]\n'},
            {"c.yaml": f"{opener}\n  status: complete\n"},
        )
        assert "r.py" in _config_paths(reqs)


@pytest.mark.parametrize(
    ("name", "before_text", "after_text"),
    [
        # #808 round 3 Obj-1: a decoded newline would split into two git grep patterns.
        ("c.toml", '"timeout\\nretry" = 30\n', '"timeout\\nretry" = 40\n'),
        # #808 round 3 Obj-2: an unpaired surrogate does not encode as a subprocess argument.
        ("c.json", '{"a\\ud800b": 1}\n', '{"a\\ud800b": 2}\n'),
        # #808 round 4 Obj-1: an empty JSON key must reach the guard, not be skipped for `timeout`.
        ("c.json", '{"": 1, "timeout": 30}\n', '{"": 2, "timeout": 30}\n'),
    ],
)
def test_unsafe_decoded_key_is_unresolved_and_keeps_symbols(
    tmp_path: Path, name: str, before_text: str, after_text: str
) -> None:
    after: dict[str, str | None] = {"m.py": "def f():\n    return 2\n", name: after_text}
    before: dict[str, str | None] = {
        **SYMBOL_BEFORE,
        "t.py": 'cfg["timeout"]\ncfg["retry"]\ncfg["a"]\n',
        name: before_text,
    }
    reqs, notes = _run(tmp_path, before, after)
    assert {r.path for r in reqs if r.priority is at.Priority.CALLER and not r.note} == {"u.py"}
    assert not _config_paths(reqs)
    assert [n.reason for n in notes if n.what.endswith(name)] == ["config_key_unresolved"]
