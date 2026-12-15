"""``[executors.<name>]`` / ``[executor_pool]`` config (ADR-2026-10-09-23 unit 4a)."""

from __future__ import annotations

from pathlib import Path

import pytest

from spirrow_mindwire.config import MindwireSettings, load_settings

_POOL = (
    "[executor_pool]\nliveness_ttl_s = 120\noffline_park_after_s = 1800\n"
    "version_match_park_after_s = 3600\n"
)


def _load(tmp_path: Path, body: str) -> MindwireSettings:
    cfg = tmp_path / "mindwire.toml"
    cfg.write_text("schema_version = 1\n" + body, "utf-8")
    return load_settings(cfg)


def test_no_executors_table_is_the_default() -> None:
    s = MindwireSettings()
    assert s.executors == {}
    assert s.executor_pool.offline_park_after_s is None


def test_local_row_is_read(tmp_path: Path) -> None:
    s = _load(
        tmp_path,
        '[executors.sg-tomtebo-01]\ntransport = "local"\nprojects = ["spirrow-mindwire"]\n' + _POOL,
    )
    row = s.executors["sg-tomtebo-01"]
    assert row.transport == "local"
    assert row.capabilities == ()
    assert row.slots == 1


def test_wildcard_capability_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"'\*' is reserved"):
        _load(
            tmp_path,
            '[executors.a]\ncapabilities = ["*"]\nprojects = ["p"]\n' + _POOL,
        )


def test_remote_row_is_read_with_a_magickit_url(tmp_path: Path) -> None:
    s = _load(
        tmp_path,
        '[executors.sg-proof-dev-01]\ntransport = "remote"\ncapabilities = ["ue"]\n'
        'projects = ["spirrow-playproof"]\n' + _POOL + 'magickit_url = "http://mk:8000"\n',
    )
    assert s.executors["sg-proof-dev-01"].transport == "remote"
    assert s.executor_pool.magickit_url == "http://mk:8000"


def test_remote_row_without_a_magickit_url_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="magickit_url must be set"):
        _load(
            tmp_path,
            '[executors.sg-proof-dev-01]\ntransport = "remote"\n'
            'projects = ["spirrow-playproof"]\n' + _POOL,
        )


def test_remote_row_with_empty_projects_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _load(
            tmp_path,
            '[executors.sg-proof-dev-01]\ntransport = "remote"\nprojects = []\n'
            + _POOL
            + 'magickit_url = "http://mk:8000"\n',
        )


def test_two_local_rows_are_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at most one"):
        _load(
            tmp_path,
            '[executors.a]\nprojects = ["p"]\n[executors.b]\nprojects = ["q"]\n' + _POOL,
        )


def test_executors_without_pool_numbers_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no built-in default"):
        _load(tmp_path, '[executors.a]\nprojects = ["p"]\n')


def test_row_without_projects_is_refused(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _load(tmp_path, "[executors.a]\nslots = 1\n" + _POOL)
