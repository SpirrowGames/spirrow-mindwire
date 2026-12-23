"""T6: the local Tier-C rules file is retired (T-tierc-rules-source-in-spirrow-docs, Bohr msg-11809
§5).

This file used to pin the startup drift warning between ``<data_dir>/config/tierc_rules.toml``
and the packaged template. Both are gone: the six articles are read from spirrow-docs ``main``.
What is pinned now is that the local file can no longer be mistaken for the live text:

* ``[decider.tierc].rules_path`` in ``mindwire.toml`` makes the settings load fail (= no start);
* a leftover ``<data_dir>/config/tierc_rules.toml`` is never what Jev judges with or what the PUT
  sends (judging side: ``tests/test_tierc_rules_wiring.py::TestBuildConductor``; PUT side:
  ``tests/test_decision_request.py::TestCliRulesOrigin::test_local_rules_file_is_never_read``);
  the Conductor says once at start that it is not read;
* nothing in ``src`` names the packaged template or ``init-config tierc-rules`` any more.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError
from test_tierc_rules_source import RULES_V1, RULES_V2, Docs

from spirrow_mindwire import cli
from spirrow_mindwire.config import MindwireSettings

SRC = Path(__file__).resolve().parent.parent / "src" / "spirrow_mindwire"


class TestLocalFileRetired:
    def test_rules_path_refuses_the_settings_load(self, tmp_path: Path) -> None:
        with pytest.raises(ValidationError, match="rules_path was removed"):
            MindwireSettings.model_validate(
                {"decider": {"tierc": {"rules_path": str(tmp_path / "x.toml")}}}
            )

    def test_init_config_is_gone(self) -> None:
        with pytest.raises(SystemExit):
            cli.main(["init-config", "tierc-rules"])

    def test_src_never_names_the_template_or_the_resolver(self) -> None:
        names = (
            "tierc_rules_template_path",
            "resolve_tierc_rules_path",
            "def tierc_rules_drift",
            "init-config tierc-rules`",
            "tierc_rules.default.toml",
        )
        offenders = [
            f"{p.relative_to(SRC)}: {n}"
            for p in SRC.rglob("*.py")
            for n in names
            if n in p.read_text(encoding="utf-8")
        ]
        assert offenders == []

    def test_conductor_says_the_local_file_is_not_read(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
    ) -> None:
        from test_loop_runner import _conductor_settings
        from test_tierc_gate_enforce import _build as build_conductor

        from spirrow_mindwire.config import DeciderConfig, DeciderTierCConfig, PathsConfig

        monkeypatch.delenv("MINDWIRE_DECIDER_BACKEND", raising=False)
        monkeypatch.setenv("MINDWIRE_LEXORA_URL", "http://lexora.test")
        monkeypatch.delenv("MINDWIRE_MAGICKIT_MCP_URL", raising=False)
        docs = Docs(tmp_path / "docs")
        docs.publish(RULES_V1)
        docs.clone = tmp_path / "spirrow-docs-ro"
        docs.make_clone()
        local = tmp_path / "config" / "tierc_rules.toml"
        local.parent.mkdir(parents=True)
        local.write_bytes(RULES_V2)
        settings: Any = _conductor_settings().model_copy(
            update={
                "paths": PathsConfig(data_dir=tmp_path),
                "decider": DeciderConfig(
                    backend="lexora",
                    tierc=DeciderTierCConfig(mode="annotate", questions="tierc-v2"),
                ),
            }
        )
        with caplog.at_level(logging.INFO):
            build_conductor(settings)
        said = [r.getMessage() for r in caplog.records if "is not read" in r.getMessage()]
        assert len(said) == 1 and "tierc_rules.toml" in said[0]
