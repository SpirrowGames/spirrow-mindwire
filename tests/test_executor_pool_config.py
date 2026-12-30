"""``[executors.<name>]`` / ``[executor_pool]`` config (ADR-2026-10-09-23 unit 4a)."""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from spirrow_mindwire.config import (
    ExecutorLocalConfig,
    ExecutorPoolConfig,
    MindwireSettings,
    load_settings,
)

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


@pytest.mark.parametrize(
    "knob", ["liveness_ttl_s", "offline_park_after_s", "version_match_park_after_s"]
)
@pytest.mark.parametrize("value", ["inf", "nan"])
def test_a_non_finite_timing_knob_is_refused_at_load(tmp_path: Path, knob: str, value: str) -> None:
    """TOML accepts ``inf``, and ``gt=0`` lets it through; ``math.ceil`` of the liveness TTL then
    raised ``OverflowError`` in the first remote report read (gate finding 3 on #716)."""
    pool = "".join(
        f"{knob} = {value}\n" if line.startswith(knob) else line
        for line in _POOL.splitlines(keepends=True)
    )
    with pytest.raises(ValidationError, match=knob):
        _load(tmp_path, '[executors.a]\nprojects = ["p"]\n' + pool)


def test_remote_row_is_read_with_a_magickit_url(tmp_path: Path) -> None:
    s = _load(
        tmp_path,
        '[executors.sg-proof-dev-01]\ntransport = "remote"\ncapabilities = ["ue"]\n'
        'projects = ["spirrow-playproof"]\n'
        + _POOL
        + 'magickit_url = "http://mk:8000"\nexecutor_recover = true\n',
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


@pytest.mark.parametrize("recover", [None, "false"])
def test_remote_row_without_executor_recover_is_refused(
    tmp_path: Path, recover: str | None
) -> None:
    """msg-12683 Obj-24-1: remote with recover OFF is refused at load, with no value echoed."""
    line = "" if recover is None else f"executor_recover = {recover}\n"
    with pytest.raises(ValueError, match="executor_recover") as err:
        _load(
            tmp_path,
            '[executors.sg-proof-dev-01]\ntransport = "remote"\n'
            'projects = ["spirrow-playproof"]\n'
            + _POOL
            + 'magickit_url = "http://mk:8000"\n'
            + line,
        )
    assert "mk:8000" not in str(err.value)


def test_local_only_ledger_with_recover_off_is_read(tmp_path: Path) -> None:
    """INV-0: no remote row, recover OFF — read as before."""
    s = _load(tmp_path, '[executors.sg-tomtebo-01]\nprojects = ["p"]\n' + _POOL)
    assert s.executor_pool.executor_recover is False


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


@pytest.mark.parametrize(
    "url",
    [
        "http://mk:invalid",
        "mk:8000",
        "ftp://mk",
        "http://",
        "http://mk/?a=1",
        "http://mk/#f",
        "http://mk:0",
        "http://mk:65536",
        "https://operator:secret@mk.example",
        "https://operator@mk.example",
        "http://@mk",
    ],
    ids=[
        "bad-port",
        "no-scheme",
        "not-http",
        "no-host",
        "query",
        "fragment",
        "port-0",
        "port-65536",
        "userinfo-password",
        "userinfo-user",
        "userinfo-empty",
    ],
)
def test_magickit_url_must_be_a_plain_http_root(url: str) -> None:
    with pytest.raises(ValidationError, match=r"\[executor_pool\]\.magickit_url"):
        ExecutorPoolConfig(magickit_url=url)
    with pytest.raises(ValidationError, match=r"\[executor_local\]\.magickit_url"):
        ExecutorLocalConfig(name="sg-proof-dev-01", projects={"p": "p"}, magickit_url=url)


@pytest.mark.parametrize(
    "url", ["http://mk:8000", "https://mk.example/base/", "http://mk:1", "http://mk:65535"]
)
def test_magickit_url_plain_http_roots_are_accepted(url: str) -> None:
    assert ExecutorPoolConfig(magickit_url=url).magickit_url == url


def test_magickit_url_refusal_does_not_echo_credentials() -> None:
    for model in (
        lambda u: ExecutorPoolConfig(magickit_url=u),
        lambda u: ExecutorLocalConfig(name="sg-proof-dev-01", projects={"p": "p"}, magickit_url=u),
    ):
        for url in (
            "https://operator:secret@mk.example",
            "http://operator:secret@mk:invalid",
            "https://operator:se/cret@mk.example",
        ):
            with pytest.raises(ValidationError) as info:
                model(url)
            assert "secret" not in str(info.value)
            assert "se/cret" not in str(info.value)
            assert info.value.__cause__ is None


def test_magickit_url_refusal_through_load_does_not_echo_credentials(tmp_path: Path) -> None:
    url = "https://operator:secret@mk.example"
    for body in (
        _POOL + f'magickit_url = "{url}"\n',
        f'[executor_local]\nname = "sg-proof-dev-01"\nmagickit_url = "{url}"\n'
        '[executor_local.projects]\np = "p"\n',
    ):
        with pytest.raises(Exception) as info:
            _load(tmp_path, body)
        assert "userinfo" in str(info.value)
        assert "secret" not in str(info.value)


# Long enough that pydantic abbreviates the input and the abbreviation drops the ``@``.
_LONG_CREDENTIAL_URL = "https://u:secret" + "x" * 100 + "@mk.example/" + "y" * 100


@pytest.mark.parametrize("url", [_LONG_CREDENTIAL_URL, "https://u:se/cret@mk.example"])
def test_long_credential_url_refusal_through_load_echoes_no_password(
    tmp_path: Path, url: str
) -> None:
    for section, body in (
        ("executor_pool", _POOL + f'magickit_url = "{url}"\n'),
        (
            "executor_local",
            f'[executor_local]\nname = "sg-proof-dev-01"\nmagickit_url = "{url}"\n'
            '[executor_local.projects]\np = "p"\n',
        ),
    ):
        with pytest.raises(Exception) as info:
            _load(tmp_path, body)
        text = str(info.value)
        assert f"[{section}].magickit_url" in text
        assert "secret" not in text
        assert "se/cret" not in text and "cret@" not in text


@pytest.mark.parametrize("name", ["a/../b", "..", ".", "a?b", "a#b", "a b", "a%2Fb", "-a"])
def test_executor_local_name_must_fit_the_url_with_a_magickit_url(name: str) -> None:
    with pytest.raises(ValidationError, match="cannot be sent to Magickit"):
        ExecutorLocalConfig(name=name, projects={"p": "p"}, magickit_url="http://mk:8000")
    # Without a URL the name never becomes a path segment: stdout reporting is unchanged (INV-0).
    assert ExecutorLocalConfig(name=name, projects={"p": "p"}).name == name


@pytest.mark.parametrize(
    ("value", "expected"),
    [("true", True), ("false", False), ('"true"', None), ("True", None)],
)
def test_executor_recover_reads_like_the_sweep(
    tmp_path: Path, value: str, expected: bool | None
) -> None:
    """Thread msg-13988 Einstein advisory 1: the same examples tests/Test-ExecutorRecoverGate.ps1
    feeds Get-ExecutorRecoverEnabled read the same way here — the literals true/false as bools,
    anything else refused (``None``), so neither side reads "off" where the other reads "on"."""
    body = '[executors.sg-tomtebo-01]\nprojects = ["p"]\n' + _POOL + f"executor_recover = {value}\n"
    if expected is None:
        # A TOML parse error (True) or a ValidationError ("true").
        with pytest.raises(ValueError):
            _load(tmp_path, body)
    else:
        assert _load(tmp_path, body).executor_pool.executor_recover is expected


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ('"executor\\u005frecover" = true\n', True),
        ("'executor_recover' = true\n", True),
        ('"executor_\\U00000072ecover" = true\n', True),
    ],
)
def test_escaped_or_quoted_key_is_decoded_by_python(
    tmp_path: Path, body: str, expected: bool
) -> None:
    """PR-gate round 1, obj 2/3 and round 2, obj 3: the spellings
    tests/Test-ExecutorRecoverGate.ps1 decodes as the key and reads 'on' (keeping its mismatch
    check) are decoded here as the key, on."""
    full = '[executors.sg-tomtebo-01]\nprojects = ["p"]\n' + _POOL + body
    assert _load(tmp_path, full).executor_pool.executor_recover is expected


@pytest.mark.parametrize(
    "projects",
    ['["""a\\"""b"""]', '["""p"""]'],
)
def test_escaped_triple_quote_before_enabled_setting(tmp_path: Path, projects: str) -> None:
    """PR #761 gate round 2, obj 2: the fixtures tests/Test-ExecutorRecoverGate.ps1 reads as
    'on' — an escaped quote inside a multi-line basic string does not close it — read on here."""
    body = f"[executors.sg-tomtebo-01]\nprojects = {projects}\n\n" + _POOL
    body += "executor_recover = true\n"
    assert _load(tmp_path, body).executor_pool.executor_recover is True


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        ("executor_pool = { executor_recover = false }\n", False),
        ("executor_pool = {}\n", False),
        ("executor_pool = { executor_recover = true }\n", True),
        # Round 4 obj 4: string members and quoted keys, decoded by the sweep too.
        ('executor_pool = { magickit_url = "http://x", executor_recover = false }\n', False),
        ('executor_pool = { magickit_url = "http://x" }\n', False),
        ("executor_pool = { magickit_url = 'http://x', \"executor_recover\" = false }\n", False),
        ('executor_pool = { magickit_url = "http://x", "executor_recover" = true }\n', True),
    ],
)
def test_simple_inline_table_reads_like_the_sweep(
    tmp_path: Path, body: str, expected: bool
) -> None:
    """PR #761 gate round 3 obj 2 / round 4 obj 4: the inline tables
    tests/Test-ExecutorRecoverGate.ps1 decodes itself (explicit false, ``{}`` and an absent member
    off without the CLI, true on, with or without string members and quoted keys) read the same
    here."""
    pool = _load(tmp_path, body).executor_pool
    assert (pool.executor_recover if pool is not None else False) is expected
