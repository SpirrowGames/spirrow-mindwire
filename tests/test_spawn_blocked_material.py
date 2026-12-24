"""T-decision-material-carries-spawn-blocked (Bohr msg-11446 v1 / msg-11448 v2, Einstein go).

What this pins:

* :func:`blocked_identities` over the shipped table is
  ``{"fermi": "web_ai_chat", "noether": "duet_app"}`` — the ONE
  place the shipped list is asserted (msg-11448 §5, Obj-1-1); an operator row adds to it and a
  ``terminal_coding_agent`` row is left out;
* it agrees, key by key, with ``Conductor._spawn_blocked`` built from the same table, and both
  answer ``None`` for a name the table does not hold and for a ``terminal_coding_agent`` row;
* the magickit fixture ``decision_material_spawn_blocked_v1.json`` (copied verbatim from
  spirrow-magickit ``tests/fixtures/``) and the CLI's ``spawn_blocked_json`` pass the same shape
  check — string keys that are ADR-11 partition keys, string values. Values are NOT compared:
  shape compatibility only (msg-11448 §5).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest
from test_conductor_core import _FakeChatroomMcp, _ScriptedDispatcher, _thread_ref

from spirrow_mindwire.conductor.core import Conductor
from spirrow_mindwire.conductor.handoff import Handoff, HandoffKind
from spirrow_mindwire.identity.embodiment import (
    blocked_embodiment,
    blocked_identities,
    normalize_embodiment_table,
)
from spirrow_mindwire.identity.normalize import normalize_identity_key
from spirrow_mindwire.value_objects import Role

_FIXTURE = Path(__file__).parent / "fixtures" / "decision_material_spawn_blocked_v1.json"

_ROSTER: Mapping[str, Role] = {
    "Bohr": Role.PROPOSER,
    "Heisenberg": Role.IMPLEMENTER,
    "Einstein": Role.NAYSAYER,
}


def _assert_spawn_blocked_shape(value: Any) -> None:
    """The receiver's shape (str -> str object, may be empty) plus ADR-11-normalised keys."""
    assert isinstance(value, dict)
    for k, v in value.items():
        assert isinstance(k, str) and isinstance(v, str)
        assert normalize_identity_key(k) == k


def test_shipped_defaults_are_fermi_and_noether() -> None:
    # The single place the shipped list is asserted: when a shipped default changes
    # (T-fermi-embodiment-redefinition, T-noether-duet-background-identity), this test changes.
    assert blocked_identities(normalize_embodiment_table({})) == {
        "fermi": "web_ai_chat",
        "noether": "duet_app",
    }


def test_operator_rows_add_and_terminal_rows_are_left_out() -> None:
    table = normalize_embodiment_table(
        {"Sagan": "unknown", "Curie": "terminal_coding_agent", " FEYNMAN ": "web_ai_chat"}
    )
    blocked = blocked_identities(table)
    assert blocked["sagan"] == "unknown"
    assert blocked[normalize_identity_key(" FEYNMAN ")] == "web_ai_chat"
    assert "curie" not in blocked
    assert blocked["fermi"] == "web_ai_chat"


def test_empty_table_blocks_nobody() -> None:
    assert blocked_identities(normalize_embodiment_table({}, include_defaults=False)) == {}


def _conductor(identity_embodiment: Mapping[str, str]) -> Conductor:
    mcp = _FakeChatroomMcp()
    return Conductor(
        mcp=mcp,
        dispatcher=_ScriptedDispatcher(mcp, {}),
        thread_ref=_thread_ref(),
        roster=_ROSTER,
        naysayer_identity="Einstein",
        max_rounds=40,
        identity_embodiment=identity_embodiment,
    )


_OPERATOR_TABLE = {"Sagan": "unknown", "Curie": "terminal_coding_agent", "Lovelace": "carrier"}


def test_conductor_spawn_blocked_agrees_per_key() -> None:
    conductor = _conductor(_OPERATOR_TABLE)
    blocked = blocked_identities(normalize_embodiment_table(_OPERATOR_TABLE))
    assert blocked  # the loop below must check something
    for name, embodiment in blocked.items():
        handoff = Handoff(kind=HandoffKind.ABSENT, token=name)
        assert conductor._spawn_blocked(handoff) == (name, embodiment)


@pytest.mark.parametrize("name", ["Curie", "curie", "Nobody", "Heisenberg"])
def test_conductor_and_blocked_identities_both_pass_unblocked_names(name: str) -> None:
    conductor = _conductor(_OPERATOR_TABLE)
    table = normalize_embodiment_table(_OPERATOR_TABLE)
    assert normalize_identity_key(name) not in blocked_identities(table)
    assert blocked_embodiment(name, table) is None
    assert conductor._spawn_blocked(Handoff(kind=HandoffKind.ABSENT, token=name)) is None


def test_magickit_fixture_has_the_receiver_shape() -> None:
    data = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    assert data["field"] == "spawn_blocked"
    _assert_spawn_blocked_shape(data["material"]["spawn_blocked"])


def test_cli_output_has_the_same_shape_as_the_fixture(monkeypatch: pytest.MonkeyPatch) -> None:
    from spirrow_mindwire.config import MindwireSettings
    from spirrow_mindwire.decision_request import cli as cli_mod

    settings = MindwireSettings.model_validate(
        {"conductor": {"identity_embodiment": dict(_OPERATOR_TABLE)}}
    )
    monkeypatch.setattr(cli_mod, "_load_spawn_settings", lambda: settings)
    extras = cli_mod._spawn_blocked_extras()
    assert "spawn_blocked_error" not in extras
    _assert_spawn_blocked_shape(json.loads(extras["spawn_blocked_json"]))
