"""``[executor_local]`` (ADR-2026-10-09-23 §2.2, unit 4b): name, project -> repo in slots_root."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from spirrow_mindwire.config import ExecutorLocalConfig, MindwireSettings


def test_absent_by_default() -> None:
    assert MindwireSettings().executor_local is None


@pytest.mark.parametrize("repo", ["", ".", "..", "a/b", "a\\b", "C:", "../x", " x"])
def test_repo_name_must_stay_under_slots_root(repo: str) -> None:
    with pytest.raises(ValidationError, match="plain repo"):
        ExecutorLocalConfig(name="sg-proof-dev-01", projects={"spirrow-playproof": repo})


def test_plain_repo_name_is_accepted() -> None:
    cfg = ExecutorLocalConfig(
        name="sg-proof-dev-01", projects={"spirrow-playproof": "spirrow-playproof"}
    )
    assert cfg.projects == {"spirrow-playproof": "spirrow-playproof"}


def test_executor_local_requires_slots_root() -> None:
    with pytest.raises(ValidationError, match="slots_root"):
        MindwireSettings.model_validate({"executor_local": {"name": "x", "projects": {"p": "p"}}})


def test_executor_local_with_slots_root_loads(tmp_path: Path) -> None:
    s = MindwireSettings.model_validate(
        {
            "loop": {"slots_root": str(tmp_path)},
            "executor_local": {"name": "x", "projects": {"p": "p"}},
        }
    )
    assert s.executor_local is not None and s.executor_local.name == "x"


def test_empty_projects_refused() -> None:
    with pytest.raises(ValidationError):
        ExecutorLocalConfig(name="x", projects={})
