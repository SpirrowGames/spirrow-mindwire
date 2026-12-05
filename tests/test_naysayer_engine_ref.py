"""Tests for :mod:`spirrow_mindwire.naysayer.engine_ref`.

Thread T-naysayer-reads-the-repo-read-only, PR-1 (design v5 msg-10785 §1'''').
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import pytest

from spirrow_mindwire.naysayer.engine_ref import (
    BuildVersion,
    EngineCase,
    EngineCaseConfigError,
    parse_engine_cases,
    resolve_engine_ref,
)
from spirrow_mindwire.naysayer.repo_read import RepoReader, ToolError

TARGET = "a" * 40
REPO = "SpirrowGames/spirrow-voxelworld"
VERSION = {"major": 5, "minor": 4, "patch": 4, "changelist": 12345}


def _git(repo: Path, *args: str) -> str:
    out = subprocess.run(
        ["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args],
        capture_output=True,
        check=True,
    )
    return out.stdout.decode().strip()


@pytest.fixture
def engine(tmp_path: Path) -> tuple[Path, str, str]:
    """An Engine clone: release commit tagged 5.4.4-release, plus a later untagged commit."""
    r = tmp_path / "ue"
    (r / "Engine" / "Build").mkdir(parents=True)
    _git(r, "init", "-q")
    build = {
        "MajorVersion": 5,
        "MinorVersion": 4,
        "PatchVersion": 4,
        "Changelist": 12345,
        "BranchName": "++UE5+Release-5.4",
    }
    (r / "Engine" / "Build" / "Build.version").write_bytes(json.dumps(build).encode())
    (r / "Engine" / "Plugins" / "Marketplace" / "X").mkdir(parents=True)
    (r / "Engine" / "Plugins" / "Marketplace" / "X" / "x.cpp").write_bytes(b"third party\n")
    (r / "Engine" / "Source").mkdir()
    (r / "Engine" / "Source" / "Prop.cpp").write_bytes(b"ConvertFromType\n")
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "release")
    release = _git(r, "rev-parse", "HEAD")
    _git(r, "tag", "-a", "5.4.4-release", "-m", "release")
    (r / "Engine" / "Source" / "Prop.cpp").write_bytes(b"later\n")
    _git(r, "commit", "-qam", "later")
    later = _git(r, "rev-parse", "HEAD")
    return r, release, later


def _raw_case(sha: str, /, **over: Any) -> dict[str, Any]:
    case: dict[str, Any] = {
        "target": {"repo": REPO, "commit": TARGET},
        "sha": sha,
        "tag": "5.4.4-release",
        "build_version": dict(VERSION),
        "basis": {
            "kind": "launcher",
            "observed": dict(VERSION),
            "built_commit": TARGET,
            "verified_by": "Takahito",
            "verified_at": "2026-12-06",
        },
    }
    for key, val in over.items():
        if key.startswith("basis."):
            case["basis"][key[6:]] = val
        else:
            case[key] = val
    return case


def _cases(sha: str, /, **over: Any) -> list[EngineCase]:
    return parse_engine_cases([_raw_case(sha, **over)])


def test_normal_path_never_gets_ref_ue(engine: tuple[Path, str, str]) -> None:
    r, release, _ = engine
    cases = _cases(release)
    # The same inputs that pass in comparison mode yield nothing in normal mode.
    got = resolve_engine_ref(
        mode="normal", repo=REPO, commit=TARGET, cases=cases, engine_git_dir=r / ".git"
    )
    assert got.source is None and got.footer == "refs=ue:off"
    ok = resolve_engine_ref(
        mode="comparison", repo=REPO, commit=TARGET, cases=cases, engine_git_dir=r / ".git"
    )
    assert ok.source is not None


def test_comparison_all_checks_pass(engine: tuple[Path, str, str]) -> None:
    r, release, _ = engine
    for over in ({}, {"basis.kind": "source_build", "basis.observed": release}):
        got = resolve_engine_ref(
            mode="comparison",
            repo=REPO,
            commit=TARGET,
            cases=_cases(release, **over),
            engine_git_dir=r / ".git",
        )
        assert got.source is not None
        assert got.footer == f"refs=ue@{release}"
        assert got.source.label == f"ref:ue@{release}"
        reader = RepoReader([got.source])
        refused = reader.read_file("ref:ue", "Engine/Plugins/Marketplace/X/x.cpp")
        assert isinstance(refused, ToolError) and refused.code == "out_of_scope"
        assert isinstance(reader.read_file("ref:ue", "Engine/Source/Prop.cpp"), dict)


@pytest.mark.parametrize(
    ("repo", "commit", "over", "use_later", "reason"),
    [
        (REPO, "b" * 40, {}, False, "no_case"),  # check 1: other commit
        ("Other/repo", TARGET, {}, False, "no_case"),  # check 1: other repo
        (REPO, TARGET, {"basis.built_commit": "c" * 40}, False, "built_commit_mismatch"),
        (REPO, TARGET, {"sha": "d" * 40}, False, "sha_missing"),
        (REPO, TARGET, {}, True, "tag_mismatch"),  # sha exists but is not the tag's commit
        (REPO, TARGET, {"tag": "5.4.3-release"}, False, "tag_mismatch"),
        (
            REPO,
            TARGET,
            {
                "build_version": {**VERSION, "patch": 3},
                "basis.observed": {**VERSION, "patch": 3},
            },
            False,
            "build_version_mismatch",
        ),
        (
            REPO,
            TARGET,
            {"basis.observed": {**VERSION, "changelist": 1}},
            False,
            "observed_mismatch",
        ),
        (
            REPO,
            TARGET,
            {"basis.kind": "source_build", "basis.observed": "e" * 40},
            False,
            "observed_mismatch",
        ),
    ],
)
def test_comparison_checks_each_refuse(
    engine: tuple[Path, str, str],
    repo: str,
    commit: str,
    over: dict[str, Any],
    use_later: bool,
    reason: str,
) -> None:
    r, release, later = engine
    sha = later if use_later else release
    got = resolve_engine_ref(
        mode="comparison",
        repo=repo,
        commit=commit,
        cases=_cases(sha, **over),
        engine_git_dir=r / ".git",
    )
    assert got.source is None
    assert got.footer == f"refs=ue:unverified({reason})"


def test_comparison_without_clone_or_with_duplicate_case(engine: tuple[Path, str, str]) -> None:
    r, release, _ = engine
    got = resolve_engine_ref(
        mode="comparison", repo=REPO, commit=TARGET, cases=_cases(release), engine_git_dir=None
    )
    assert got.footer == "refs=ue:unverified(no_engine_clone)"
    dup = _cases(release) + _cases(release)
    got = resolve_engine_ref(
        mode="comparison", repo=REPO, commit=TARGET, cases=dup, engine_git_dir=r / ".git"
    )
    assert got.footer == "refs=ue:unverified(ambiguous_case)"


@pytest.mark.parametrize(
    "over",
    [
        {"tag": "5.4.4"},
        {"sha": "HEAD"},
        {"target": {"repo": "noslash", "commit": TARGET}},
        {"basis.kind": "fork"},
        {"basis.kind": "source_build", "basis.observed": {"major": 5}},
        {"build_version": {**VERSION, "major": "5"}},
        {"basis.verified_by": ""},
    ],
)
def test_parse_rejects_malformed(over: dict[str, Any]) -> None:
    with pytest.raises(EngineCaseConfigError):
        parse_engine_cases([_raw_case("f" * 40, **over)])


def test_parse_empty_and_shape() -> None:
    assert parse_engine_cases(None) == []
    with pytest.raises(EngineCaseConfigError):
        parse_engine_cases({"not": "a list"})
    (case,) = parse_engine_cases([_raw_case("f" * 40)])
    assert case.build_version == BuildVersion(5, 4, 4, 12345)
    assert case.basis.observed == BuildVersion(5, 4, 4, 12345)


@pytest.mark.parametrize(
    "patch",
    [4.9, 4.0, "4", True, -4, None],
)
def test_build_version_fields_are_strict(tmp_path: Path, patch: object) -> None:
    """Gate round 1 Obj 3: Build.version fields are never coerced to match the config."""
    r = tmp_path / "ue"
    (r / "Engine" / "Build").mkdir(parents=True)
    _git(r, "init", "-q")
    build: dict[str, object] = {
        "MajorVersion": 5,
        "MinorVersion": 4,
        "Changelist": 12345,
        "PatchVersion": patch,
    }
    if patch is None:
        del build["PatchVersion"]
    (r / "Engine" / "Build" / "Build.version").write_bytes(json.dumps(build).encode())
    _git(r, "add", ".")
    _git(r, "commit", "-qm", "release")
    release = _git(r, "rev-parse", "HEAD")
    _git(r, "tag", "-a", "5.4.4-release", "-m", "release")
    got = resolve_engine_ref(
        mode="comparison",
        repo=REPO,
        commit=TARGET,
        cases=_cases(release),
        engine_git_dir=r / ".git",
    )
    assert got.source is None
    assert got.footer == "refs=ue:unverified(build_version_unreadable)"
