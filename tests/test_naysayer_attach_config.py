"""``[naysayer_gating.attach]`` — the PR gate's code-attachment switch.

Thread T-naysayer-reads-the-repo-read-only: Takahito's ruling msg-15778 (B, PR gate only) and
Bohr's plan msg-15797 (the switch lives in the host ``mindwire.toml``, off by default in code).
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
from pydantic import ValidationError

from spirrow_mindwire.config import NaysayerAttachConfig, NaysayerGatingConfig, load_settings


@pytest.fixture(autouse=True)
def _clear_mindwire_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in [k for k in os.environ if k.startswith("MINDWIRE_")]:
        monkeypatch.delenv(key, raising=False)


def test_attach_is_off_by_default(tmp_path: Path) -> None:
    assert NaysayerGatingConfig().attach.enabled is False
    assert load_settings(tmp_path / "absent.toml").naysayer_gating.attach.enabled is False
    cfg = tmp_path / "mindwire.toml"
    cfg.write_text("[naysayer_gating]\nshadow = false\n", encoding="utf-8")
    assert load_settings(cfg).naysayer_gating.attach.enabled is False


def test_attach_read_from_toml(tmp_path: Path) -> None:
    cfg = tmp_path / "mindwire.toml"
    cfg.write_text("[naysayer_gating.attach]\nenabled = true\n", encoding="utf-8")
    s = load_settings(cfg)
    assert s.naysayer_gating.attach.enabled is True
    # The sub-table leaves the sibling gating knobs at their defaults.
    assert s.naysayer_gating.max_review_rounds == 0


def test_env_overrides_toml(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = tmp_path / "mindwire.toml"
    cfg.write_text("[naysayer_gating.attach]\nenabled = true\n", encoding="utf-8")
    monkeypatch.setenv("MINDWIRE_NAYSAYER_GATING__ATTACH__ENABLED", "false")
    assert load_settings(cfg).naysayer_gating.attach.enabled is False


@pytest.mark.parametrize("body", ['enabled = "maybe"', "enable = true"])
def test_malformed_switch_is_refused(tmp_path: Path, body: str) -> None:
    """A misspelt key or a non-boolean value is refused by load_settings, not guessed."""
    cfg = tmp_path / "mindwire.toml"
    cfg.write_text(f"[naysayer_gating.attach]\n{body}\n", encoding="utf-8")
    with pytest.raises(ValidationError):
        load_settings(cfg)


@pytest.mark.parametrize("enabled", [True, False])
def test_attach_settings_follow_the_loaded_switch(tmp_path: Path, enabled: bool) -> None:
    from spirrow_mindwire.naysayer.attach_gate import attach_settings_from

    cfg = tmp_path / "mindwire.toml"
    cfg.write_text(
        f"[naysayer_gating.attach]\nenabled = {'true' if enabled else 'false'}\n", encoding="utf-8"
    )
    s = load_settings(cfg)
    a = attach_settings_from(s)
    assert a.enabled is enabled
    assert a.reviews_path == s.paths.data_dir / "state" / "attach-reviews.jsonl"
    assert a.gatherer is not None  # the bare-repository gatherer (PR 1b)


def test_composition_root_threads_attach_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    from spirrow_mindwire.loop_runner import build_pr_review_driver
    from spirrow_mindwire.naysayer.attach_gate import AttachSettings

    seen: dict[str, object] = {}

    def fake_driver(**kwargs: object) -> object:
        seen.update(kwargs)
        return object()

    monkeypatch.setattr("spirrow_mindwire.loop_runner.NaysayerPrReviewDriver", fake_driver)
    wanted = AttachSettings(enabled=True, reviews_path=Path("x.jsonl"))
    # The loaded switch is the one source: an ``enabled`` passed in ``attach`` is overridden.
    build_pr_review_driver(NaysayerGatingConfig(), attach=wanted)
    off = seen["attach"]
    assert isinstance(off, AttachSettings)
    assert off.enabled is False
    assert off.reviews_path == Path("x.jsonl")
    on_cfg = NaysayerGatingConfig(attach=NaysayerAttachConfig(enabled=True))
    build_pr_review_driver(on_cfg, attach=AttachSettings(reviews_path=Path("y.jsonl")))
    on = seen["attach"]
    assert isinstance(on, AttachSettings)
    assert on.enabled is True
    assert on.reviews_path == Path("y.jsonl")
