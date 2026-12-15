"""T-dispatcher-thread-spec-pin-mapping — the (project, thread) → spec table and its resolver.

Design D-6 (msg-11424, extended by Obj-1-2 / Obj-3-1 / Obj-4-1): real git
repositories built in ``tmp_path`` — a bare ``origin`` and a working clone —
exercise :func:`~spirrow_mindwire.spec_pin.resolve_entry` through the writer
and through the ``check`` CLI:

- unmapped → bootstrap
- mapped, spec on origin/main → resolved, and the written pin passes the
  existing reader (``spec/design/verify.py`` ``_resolve_pin``) as RESOLVED
- fetch failure / path not on main / path is a directory / spec_id mismatch /
  no front-matter spec_id / repo mismatch / detached HEAD → abort, no pin
- the check CLI fails with the writer's cause on the same cases
- the mapping file loader refuses malformed files and duplicate keys
"""

from __future__ import annotations

import importlib.util
import subprocess
from pathlib import Path
from types import ModuleType

import pytest
import yaml

from spirrow_mindwire.spec_pin import (
    PinDispatchAbortError,
    SpecPinEntry,
    SpecPinMapError,
    SpecPinWriter,
    _check_main,
    default_map_path,
    load_mapping,
    parse_mapping,
    resolve_entry,
)
from spirrow_mindwire.value_objects import Role

_REPO_ROOT = Path(__file__).resolve().parents[1]
_PROJECT = "spirrow-lexora"
_THREAD = "T-syntax-units-api"
_SPEC_ID = "SPEC-2099-01-01-syntax-units"
_SPEC_PATH = "docs/design/syntax-units-spec.md"
_SPEC_BODY = f"---\nspec_id: {_SPEC_ID}\nthread: {_THREAD}\n---\n# body\n"


def _load_verify() -> ModuleType:
    path = _REPO_ROOT / "spec" / "design" / "verify.py"
    spec = importlib.util.spec_from_file_location("_spec_pin_mapping_verify", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "user.email=t@example.com", "-c", "user.name=test", *args],
        cwd=str(cwd),
        capture_output=True,
        check=True,
    )
    return proc.stdout.decode("utf-8").strip()


def _make_origin_and_clone(
    tmp_path: Path,
    *,
    repo_name: str = "spirrow-lexora",
    files: dict[str, str] | None = None,
) -> Path:
    """A bare origin ``<repo_name>.git`` holding *files* on main, and a clone on a feature branch.

    The origin URL is written in POSIX form: the reader's repo-name rule
    (``verify._origin_basename``, mirrored by the writer) splits on ``/``.
    """
    root = tmp_path / repo_name
    root.mkdir()
    origin = root / f"{repo_name}.git"
    _git(root, "init", "-q", "--bare", "-b", "main", str(origin))
    seed = root / "seed"
    _git(root, "clone", "-q", origin.as_posix(), str(seed))
    _git(seed, "checkout", "-q", "-b", "main")
    for rel, text in (files if files is not None else {_SPEC_PATH: _SPEC_BODY}).items():
        target = seed / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8", newline="\n")
    (seed / "README.md").write_text("seed\n", encoding="utf-8")
    _git(seed, "add", "-A")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(seed, "push", "-q", "origin", "main")
    clone = root / "clone"
    _git(root, "clone", "-q", origin.as_posix(), str(clone))
    _git(clone, "checkout", "-q", "-b", "feature/work")
    return clone


def _entry(**overrides: str) -> SpecPinEntry:
    values = {
        "project": _PROJECT,
        "thread": _THREAD,
        "spec_id": _SPEC_ID,
        "repo": "spirrow-lexora",
        "path": _SPEC_PATH,
    }
    values.update(overrides)
    return SpecPinEntry(**values)


def _writer(clone: Path, entry: SpecPinEntry) -> SpecPinWriter:
    return SpecPinWriter(
        pin_target_dir=clone,
        mapping=parse_mapping(
            {
                "entries": [
                    {
                        "project": entry.project,
                        "thread": entry.thread,
                        "spec_id": entry.spec_id,
                        "repo": entry.repo,
                        "path": entry.path,
                    }
                ]
            }
        ),
    )


def _abort_cause(clone: Path, entry: SpecPinEntry) -> str:
    writer = _writer(clone, entry)
    with pytest.raises(PinDispatchAbortError) as exc_info:
        writer.write_before_dispatch(Role.IMPLEMENTER, entry.thread, project=entry.project)
    assert not (clone / ".mindwire" / "pin").exists(), "an abort must not leave a pin behind"
    return exc_info.value.cause


def _check_args(clone: Path, entry: SpecPinEntry) -> list[str]:
    return [
        "check",
        "--clone",
        str(clone),
        "--project",
        entry.project,
        "--thread",
        entry.thread,
        "--spec-id",
        entry.spec_id,
        "--repo",
        entry.repo,
        "--path",
        entry.path,
    ]


# --------------------------------------------------------------------------- #
# Writer: unmapped → bootstrap, mapped → resolved (round-trips through the reader)
# --------------------------------------------------------------------------- #


def test_unmapped_thread_gets_bootstrap(tmp_path: Path) -> None:
    clone = _make_origin_and_clone(tmp_path)
    writer = _writer(clone, _entry())
    writer.write_before_dispatch(Role.IMPLEMENTER, "T-other", project=_PROJECT)
    pin = yaml.safe_load((clone / ".mindwire" / "pin").read_text(encoding="utf-8"))
    assert pin["mode"] == "bootstrap"


def test_mapped_thread_gets_resolved_pin_that_the_reader_accepts(tmp_path: Path) -> None:
    clone = _make_origin_and_clone(tmp_path)
    writer = _writer(clone, _entry())
    writer.write_before_dispatch(Role.IMPLEMENTER, _THREAD, project=_PROJECT)
    pin = yaml.safe_load((clone / ".mindwire" / "pin").read_text(encoding="utf-8"))
    main_tip = _git(clone, "rev-parse", "refs/remotes/origin/main")
    assert "mode" not in pin
    assert pin["spec_id"] == _SPEC_ID
    assert pin["thread"] == _THREAD
    assert pin["repo"] == "spirrow-lexora"
    assert pin["branch"] == "feature/work"
    assert pin["path"] == _SPEC_PATH
    assert pin["commit"] == main_tip
    assert pin["blob_sha"] == _git(clone, "rev-parse", f"{main_tip}:{_SPEC_PATH}")

    verify = _load_verify()
    result = verify._resolve_pin(clone, no_fetch=True)
    assert result.state == "RESOLVED", result.reason
    assert result.spec_id == _SPEC_ID


def test_resolved_pin_follows_origin_main_tip(tmp_path: Path) -> None:
    """Design D-3 / Obj-1-4: the commit is origin/main's tip at dispatch time."""
    clone = _make_origin_and_clone(tmp_path)
    seed = clone.parent / "seed"
    (seed / _SPEC_PATH).write_text(_SPEC_BODY + "more\n", encoding="utf-8", newline="\n")
    _git(seed, "commit", "-qam", "update spec")
    _git(seed, "push", "-q", "origin", "main")
    new_tip = _git(seed, "rev-parse", "HEAD")
    _writer(clone, _entry()).write_before_dispatch(Role.NAYSAYER, _THREAD, project=_PROJECT)
    pin = yaml.safe_load((clone / ".mindwire" / "pin").read_text(encoding="utf-8"))
    assert pin["commit"] == new_tip


# --------------------------------------------------------------------------- #
# Writer: every unresolvable case aborts with its own cause (design D-4)
# --------------------------------------------------------------------------- #


def test_abort_when_fetch_fails(tmp_path: Path) -> None:
    clone = _make_origin_and_clone(tmp_path)
    _git(
        clone,
        "remote",
        "set-url",
        "origin",
        (tmp_path / "missing" / "spirrow-lexora.git").as_posix(),
    )
    assert "fetching origin's main failed" in _abort_cause(clone, _entry())


def test_abort_when_path_not_on_main(tmp_path: Path) -> None:
    clone = _make_origin_and_clone(tmp_path, files={"other.md": "x\n"})
    assert "spec not on origin/main" in _abort_cause(clone, _entry())


def test_abort_when_path_is_a_directory(tmp_path: Path) -> None:
    """Obj-1-2: a path naming a tree must abort on the object type, not be read as a spec."""
    clone = _make_origin_and_clone(
        tmp_path, files={"docs/design/spec_id": f"spec_id: {_SPEC_ID}\n"}
    )
    cause = _abort_cause(clone, _entry(path="docs/design"))
    assert "is a tree" in cause
    assert "not a file (blob)" in cause


def test_abort_when_spec_id_differs(tmp_path: Path) -> None:
    clone = _make_origin_and_clone(tmp_path)
    cause = _abort_cause(clone, _entry(spec_id="SPEC-2099-01-01-other"))
    assert f"declares {_SPEC_ID!r}" in cause
    assert "SPEC-2099-01-01-other" in cause


def test_abort_when_front_matter_has_no_spec_id(tmp_path: Path) -> None:
    """Obj-3-1: a blob with front-matter but no ``spec_id`` fails."""
    clone = _make_origin_and_clone(tmp_path, files={_SPEC_PATH: "---\nthread: x\n---\nbody\n"})
    assert "no front-matter `spec_id`" in _abort_cause(clone, _entry())


def test_abort_when_repo_differs_even_with_same_path_and_spec_id(tmp_path: Path) -> None:
    """Obj-4-1: another repo holding the same path and spec_id is refused on the repo name."""
    clone = _make_origin_and_clone(tmp_path, repo_name="other-repo")
    cause = _abort_cause(clone, _entry())
    assert "origin is repo 'other-repo'" in cause


def test_abort_when_head_is_detached(tmp_path: Path) -> None:
    clone = _make_origin_and_clone(tmp_path)
    _git(clone, "checkout", "-q", "--detach")
    assert "no current branch" in _abort_cause(clone, _entry())


# --------------------------------------------------------------------------- #
# The check CLI runs the same routine (design v4 Obj-3-1, v5 Obj-4-1)
# --------------------------------------------------------------------------- #


def test_check_cli_passes_and_writes_no_pin(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    clone = _make_origin_and_clone(tmp_path)
    assert _check_main(_check_args(clone, _entry())) == 0
    out = yaml.safe_load(capsys.readouterr().out)
    assert out["spec_id"] == _SPEC_ID
    assert out["commit"] == _git(clone, "rev-parse", "refs/remotes/origin/main")
    assert not (clone / ".mindwire" / "pin").exists()


@pytest.mark.parametrize(
    ("files", "repo_name", "overrides"),
    [
        ({"other.md": "x\n"}, "spirrow-lexora", {}),
        ({"docs/design/spec_id": "x\n"}, "spirrow-lexora", {"path": "docs/design"}),
        ({_SPEC_PATH: "---\nthread: x\n---\n"}, "spirrow-lexora", {}),
        (None, "spirrow-lexora", {"spec_id": "SPEC-2099-01-01-other"}),
        (None, "other-repo", {}),
    ],
    ids=["not-on-main", "directory", "no-spec-id", "spec-id-differs", "repo-differs"],
)
def test_check_cli_fails_with_the_writer_cause(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    files: dict[str, str] | None,
    repo_name: str,
    overrides: dict[str, str],
) -> None:
    clone = _make_origin_and_clone(tmp_path, repo_name=repo_name, files=files)
    entry = _entry(**overrides)
    assert _check_main(_check_args(clone, entry)) == 1
    err = capsys.readouterr().err
    with pytest.raises(PinDispatchAbortError) as exc_info:
        resolve_entry(clone, entry)
    assert exc_info.value.cause in err


def test_check_cli_requires_every_entry_field(tmp_path: Path) -> None:
    args = _check_args(tmp_path, _entry())
    i = args.index("--repo")
    del args[i : i + 2]
    with pytest.raises(SystemExit) as exc_info:
        _check_main(args)
    assert exc_info.value.code == 2


# --------------------------------------------------------------------------- #
# Mapping file loader (design D-1: fail-closed)
# --------------------------------------------------------------------------- #


def test_in_repo_mapping_file_loads() -> None:
    mapping = load_mapping(default_map_path())
    assert isinstance(mapping.entries, dict)


def test_in_repo_mapping_registers_lexora_syntax_units_api() -> None:
    """The first production row (T-dispatcher-thread-spec-pin-mapping PR-2)."""
    mapping = load_mapping(default_map_path())
    entry = mapping.entry_for("spirrow-lexora", "T-syntax-units-api")
    assert entry == SpecPinEntry(
        project="spirrow-lexora",
        thread="T-syntax-units-api",
        spec_id="SPEC-2026-12-07-syntax-units-api",
        repo="spirrow-lexora",
        path="docs/design/syntax-units-spec.md",
    )
    assert mapping.entry_for("spirrow-mindwire", "T-syntax-units-api") is None


def test_loader_refuses_unparseable_yaml(tmp_path: Path) -> None:
    path = tmp_path / "map.yaml"
    path.write_text("entries: [\n", encoding="utf-8")
    with pytest.raises(SpecPinMapError, match="YAML parse error"):
        load_mapping(path)


_ROW = "  - project: p\n    thread: t\n    spec_id: S\n    repo: r\n    path: spec.md\n"


@pytest.mark.parametrize(
    "text",
    [
        # a populated table followed by a second, empty `entries` key
        "entries:\n" + _ROW + "entries: []\n",
        # an empty table followed by a populated one (order must not matter)
        "entries: []\nentries:\n" + _ROW,
        # a row field repeated inside one row
        "entries:\n" + _ROW + "    path: other.md\n",
    ],
    ids=["populated-then-empty", "empty-then-populated", "duplicate-row-field"],
)
def test_loader_refuses_duplicate_yaml_keys(tmp_path: Path, text: str) -> None:
    path = tmp_path / "map.yaml"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(SpecPinMapError, match="duplicate YAML key"):
        load_mapping(path)


def test_loader_accepts_same_field_names_in_different_rows(tmp_path: Path) -> None:
    path = tmp_path / "map.yaml"
    second = _ROW.replace("thread: t", "thread: u")
    path.write_text("entries:\n" + _ROW + second, encoding="utf-8")
    mapping = load_mapping(path)
    assert set(mapping.entries) == {("p", "t"), ("p", "u")}


def test_loader_refuses_missing_file(tmp_path: Path) -> None:
    with pytest.raises(SpecPinMapError, match="cannot read"):
        load_mapping(tmp_path / "absent.yaml")


def test_loader_refuses_duplicate_project_thread() -> None:
    row = {"project": "p", "thread": "t", "spec_id": "S", "repo": "r", "path": "a.md"}
    with pytest.raises(SpecPinMapError, match="duplicate"):
        parse_mapping({"entries": [row, dict(row, path="b.md")]})


def test_same_thread_in_two_projects_is_not_a_duplicate() -> None:
    row = {"project": "p", "thread": "t", "spec_id": "S", "repo": "r", "path": "a.md"}
    mapping = parse_mapping({"entries": [row, dict(row, project="q")]})
    assert mapping.entry_for("q", "t") is not None
    assert mapping.entry_for("x", "t") is None


@pytest.mark.parametrize(
    "data",
    [
        [],
        {"entries": {}},
        {"entries": [], "extra": 1},
        {"entries": ["row"]},
        {"entries": [{"project": "p", "thread": "t", "spec_id": "S", "repo": "r"}]},
        {
            "entries": [
                {
                    "project": "p",
                    "thread": "t",
                    "spec_id": "S",
                    "repo": "r",
                    "path": "a",
                    "commit": "x",
                }
            ]
        },
        {"entries": [{"project": "", "thread": "t", "spec_id": "S", "repo": "r", "path": "a"}]},
        {"entries": [{"project": "p", "thread": 1, "spec_id": "S", "repo": "r", "path": "a"}]},
        {"entries": [{"project": "p", "thread": "t", "spec_id": "S", "repo": "r", "path": "/a"}]},
        {"entries": [{"project": "p", "thread": "t", "spec_id": "S", "repo": "r", "path": "../a"}]},
        {"entries": [{"project": "p", "thread": "t", "spec_id": "S", "repo": "r", "path": "a\\b"}]},
    ],
)
def test_loader_refuses_malformed_documents(data: object) -> None:
    with pytest.raises(SpecPinMapError):
        parse_mapping(data)
