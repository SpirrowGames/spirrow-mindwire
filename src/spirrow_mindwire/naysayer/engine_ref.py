"""Decide whether a review gets the Unreal Engine reference source (``ref:ue``), PR-1.

Thread ``T-naysayer-reads-the-repo-read-only``, design v5 msg-10785 §1'''' (Einstein's go on
v5). Engine source is handed to the naysayer ONLY in the comparison path (PR-6 dry_run), and only
for a target ``(repo, commit)`` that an ``engine_cases`` entry pins to the Engine revision that
actually built it. Normal reviews (PR gate, design review) never get it.

Contract (each clause pinned by a test in ``tests/test_naysayer_engine_ref.py``):

- ``mode="normal"`` returns no source and the footer token ``refs=ue:off``, whatever
  ``engine_cases`` holds (``test_normal_path_never_gets_ref_ue``).
- ``mode="comparison"`` returns ``ref:ue@<sha>`` only when all five launch checks pass; any
  failure returns no source and ``refs=ue:unverified(<reason>)``. No nearby version is ever
  substituted (``test_comparison_checks_each_refuse``, ``test_comparison_all_checks_pass``):
  1. the reviewed ``(repo, commit)`` equals ``target`` exactly;
  2. ``basis.built_commit`` equals ``target.commit``;
  3. ``sha`` is a commit in the Engine clone and equals ``refs/tags/<tag>^{commit}``, where
     ``tag`` is a ``<x.y.z>-release`` tag;
  4. ``Engine/Build/Build.version`` at ``sha`` matches ``build_version``; its four version
     fields must be JSON non-negative integers (no bool, float or string is coerced), otherwise
     the reason is ``build_version_unreadable`` (``test_build_version_fields_are_strict``);
  5. ``kind=launcher``: ``observed`` matches ``build_version``; ``kind=source_build``:
     ``observed`` equals ``sha``.
- A returned source excludes ``Engine/Plugins/Marketplace/`` (msg-10568, v3 §1'')
  (``test_comparison_all_checks_pass``).
- A malformed ``engine_cases`` entry raises :class:`EngineCaseConfigError` at parse time
  (``test_parse_rejects_malformed``).

Operational contract (not machine-checkable here): the Engine clone's tags are fetched only from
Epic's official remote (v4 §1''').
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from .repo_read import GitRunner, RepoSource, git_runner

ENGINE_SOURCE_ID = "ref:ue"
ENGINE_EXCLUDED_PREFIXES = ("Engine/Plugins/Marketplace/",)
BUILD_VERSION_PATH = "Engine/Build/Build.version"

_SHA_RE = re.compile(r"^[0-9a-f]{40}$")
_RELEASE_TAG_RE = re.compile(r"^\d+\.\d+\.\d+-release$")
_REPO_RE = re.compile(r"^[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+$")


class EngineCaseConfigError(ValueError):
    """An ``engine_cases`` entry is malformed."""


@dataclass(frozen=True)
class BuildVersion:
    major: int
    minor: int
    patch: int
    changelist: int

    @classmethod
    def parse(cls, raw: object, where: str) -> BuildVersion:
        if not isinstance(raw, Mapping):
            raise EngineCaseConfigError(f"{where}: build version must be a mapping")
        vals: list[int] = []
        for key in ("major", "minor", "patch", "changelist"):
            v = raw.get(key)
            if not isinstance(v, int) or isinstance(v, bool) or v < 0:
                raise EngineCaseConfigError(f"{where}.{key}: non-negative integer required")
            vals.append(v)
        return cls(*vals)


@dataclass(frozen=True)
class EngineBasis:
    kind: Literal["launcher", "source_build"]
    observed: BuildVersion | str
    built_commit: str
    verified_by: str
    verified_at: str


@dataclass(frozen=True)
class EngineCase:
    target_repo: str
    target_commit: str
    sha: str
    tag: str
    build_version: BuildVersion
    basis: EngineBasis


def _sha(raw: object, where: str) -> str:
    if not isinstance(raw, str) or not _SHA_RE.match(raw):
        raise EngineCaseConfigError(f"{where}: 40 lowercase hex sha required")
    return raw


def _text(raw: object, where: str) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise EngineCaseConfigError(f"{where}: non-empty string required")
    return raw


def parse_engine_cases(raw: object) -> list[EngineCase]:
    """Parse the ``engine_cases`` config list (v5 §1'''' shape)."""
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise EngineCaseConfigError("engine_cases must be a list")
    cases: list[EngineCase] = []
    for i, item in enumerate(raw):
        w = f"engine_cases[{i}]"
        if not isinstance(item, Mapping):
            raise EngineCaseConfigError(f"{w}: mapping required")
        target = item.get("target")
        if not isinstance(target, Mapping):
            raise EngineCaseConfigError(f"{w}.target: mapping required")
        repo = _text(target.get("repo"), f"{w}.target.repo")
        if not _REPO_RE.match(repo):
            raise EngineCaseConfigError(f"{w}.target.repo: owner/repo required")
        tag = _text(item.get("tag"), f"{w}.tag")
        if not _RELEASE_TAG_RE.match(tag):
            raise EngineCaseConfigError(f"{w}.tag: <x.y.z>-release required")
        basis = item.get("basis")
        if not isinstance(basis, Mapping):
            raise EngineCaseConfigError(f"{w}.basis: mapping required")
        kind = basis.get("kind")
        observed: BuildVersion | str
        if kind == "launcher":
            observed = BuildVersion.parse(basis.get("observed"), f"{w}.basis.observed")
        elif kind == "source_build":
            observed = _sha(basis.get("observed"), f"{w}.basis.observed")
        else:
            raise EngineCaseConfigError(f"{w}.basis.kind: launcher | source_build required")
        cases.append(
            EngineCase(
                target_repo=repo,
                target_commit=_sha(target.get("commit"), f"{w}.target.commit"),
                sha=_sha(item.get("sha"), f"{w}.sha"),
                tag=tag,
                build_version=BuildVersion.parse(item.get("build_version"), f"{w}.build_version"),
                basis=EngineBasis(
                    kind=kind,
                    observed=observed,
                    built_commit=_sha(basis.get("built_commit"), f"{w}.basis.built_commit"),
                    verified_by=_text(basis.get("verified_by"), f"{w}.basis.verified_by"),
                    verified_at=_text(basis.get("verified_at"), f"{w}.basis.verified_at"),
                ),
            )
        )
    return cases


@dataclass(frozen=True)
class EngineRefDecision:
    """``source`` is the ``ref:ue`` source to pass, or ``None``; ``footer`` names why."""

    source: RepoSource | None
    footer: str


def _unverified(reason: str) -> EngineRefDecision:
    return EngineRefDecision(None, f"refs=ue:unverified({reason})")


def _read_build_version(run: GitRunner, sha: str) -> BuildVersion | None:
    out = run(["cat-file", "blob", f"{sha}:{BUILD_VERSION_PATH}"])
    if out.returncode != 0:
        return None
    try:
        data = json.loads(out.stdout.decode("utf-8-sig"))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(data, dict):
        return None
    fields = []
    for key in ("MajorVersion", "MinorVersion", "PatchVersion", "Changelist"):
        value = data.get(key)
        # Strict: no bool, float or numeric string is coerced (PR #655 gate round 1, Obj 3).
        if type(value) is not int or value < 0:
            return None
        fields.append(value)
    return BuildVersion(*fields)


def resolve_engine_ref(
    *,
    mode: Literal["normal", "comparison"],
    repo: str,
    commit: str,
    cases: Sequence[EngineCase],
    engine_git_dir: Path | None,
    runner: GitRunner | None = None,
) -> EngineRefDecision:
    """Apply v5 §1'''' to one review; see the module docstring for the contract."""
    if mode != "comparison":
        return EngineRefDecision(None, "refs=ue:off")
    matches = [c for c in cases if c.target_repo == repo and c.target_commit == commit]
    if not matches:
        return _unverified("no_case")  # check 1
    if len(matches) > 1:
        return _unverified("ambiguous_case")
    case = matches[0]
    if case.basis.built_commit != case.target_commit:
        return _unverified("built_commit_mismatch")  # check 2
    if engine_git_dir is None:
        return _unverified("no_engine_clone")
    run = runner or git_runner(engine_git_dir)
    if run(["cat-file", "-e", f"{case.sha}^{{commit}}"]).returncode != 0:
        return _unverified("sha_missing")  # check 3
    tag = run(["rev-parse", "--verify", "--quiet", f"refs/tags/{case.tag}^{{commit}}"])
    if tag.returncode != 0 or tag.stdout.decode().strip() != case.sha:
        return _unverified("tag_mismatch")  # check 3
    stored = _read_build_version(run, case.sha)
    if stored is None:
        return _unverified("build_version_unreadable")  # check 4
    if stored != case.build_version:
        return _unverified("build_version_mismatch")  # check 4
    if case.basis.kind == "launcher":
        if case.basis.observed != case.build_version:
            return _unverified("observed_mismatch")  # check 5
    elif case.basis.observed != case.sha:
        return _unverified("observed_mismatch")  # check 5
    source = RepoSource(ENGINE_SOURCE_ID, engine_git_dir, case.sha, ENGINE_EXCLUDED_PREFIXES)
    return EngineRefDecision(source, f"refs=ue@{case.sha}")
