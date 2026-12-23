"""Shared Tier-C rules fixture for tests (T-tierc-rules-source-in-spirrow-docs, Bohr msg-11809 §5).

The six articles are read from spirrow-docs at run time; tests use this fixed copy instead. It is
**not** the canonical text and nothing in ``src`` reads it.
"""

from __future__ import annotations

from pathlib import Path

from spirrow_mindwire.decider.questions import TierCRules, load_tierc_rules
from spirrow_mindwire.decider.rules_source import LoadedRules

TIERC_RULES_FIXTURE = Path(__file__).parent / "fixtures" / "tierc_rules.fixture.toml"


class StaticRulesSource:
    """A :class:`~spirrow_mindwire.decider.rules_source.RulesSourceLike` that always answers the
    same rules (via ``clone``, commit ``0`` * 40) and has a clone."""

    last_magickit_error: str | None = None

    def __init__(self, rules: TierCRules | Path = TIERC_RULES_FIXTURE) -> None:
        self.rules = rules if isinstance(rules, TierCRules) else load_tierc_rules(rules)

    def check_clone(self) -> str:
        return "0" * 40

    def load(self) -> LoadedRules:
        return LoadedRules(
            rules=self.rules, commit="0" * 40, via="clone", fetched_at="2026-12-11T00:00:00+00:00"
        )
